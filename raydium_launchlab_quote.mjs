import { Connection, PublicKey } from "@solana/web3.js";
import { NATIVE_MINT } from "@solana/spl-token";
import BN from "bn.js";
import {
  Raydium, LAUNCHPAD_PROGRAM, PlatformConfig, Curve, toTransferFeeConfig,
} from "@raydium-io/raydium-sdk-v2";

function throttleRpc(connection) {
  const original = connection._rpcRequest.bind(connection);
  const intervalMs = Math.max(250, Number(process.env.RAYDIUM_RPC_MIN_INTERVAL_MS || 400));
  let queue = Promise.resolve();
  let lastCall = 0;
  connection._rpcRequest = (method, args) => {
    const task = queue.then(async () => {
      const wait = intervalMs - (Date.now() - lastCall);
      if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
      lastCall = Date.now();
      return original(method, args);
    });
    queue = task.catch(() => {});
    return task;
  };
  return connection;
}

const USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";

const input = await new Promise((resolve, reject) => {
  let data = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", chunk => { data += chunk; });
  process.stdin.on("end", () => {
    try { resolve(JSON.parse(data)); } catch (error) { reject(error); }
  });
});

function output(value) {
  process.stdout.write(JSON.stringify(value));
}

try {
  const rpcUrl = process.env.SOLANA_RPC_URL || "";
  if (!rpcUrl.startsWith("https://")) throw new Error("HTTPS RPC is required");
  const mintA = new PublicKey(input.mint);
  const poolId = new PublicKey(input.poolId);
  const connection = throttleRpc(new Connection(rpcUrl, "confirmed"));
  const raydium = await Raydium.load({
    owner: new PublicKey("11111111111111111111111111111111"),
    connection,
    cluster: "mainnet",
    disableFeatureCheck: true,
    blockhashCommitment: "confirmed",
  });
  const poolInfo = await raydium.launchpad.getRpcPoolInfo({ poolId });
  if (!poolInfo || !poolInfo.configInfo) throw new Error("LaunchLab curve pool unavailable");
  const platformAccount = await connection.getAccountInfo(poolInfo.platformId);
  if (!platformAccount) throw new Error("LaunchLab platform config unavailable");
  const platformInfo = PlatformConfig.decode(platformAccount.data);
  const mintInfo = await raydium.token.getTokenInfo(mintA);
  const mintBInfo = await raydium.token.getTokenInfo(poolInfo.mintB);
  const quoteMint = String(poolInfo.mintB);
  const quoteDecimals = Number(mintBInfo.decimals);
  const solPriceUsd = Number(input.solPriceUsd || 0);
  let buyAmountRaw;
  if (quoteMint === NATIVE_MINT.toBase58()) {
    buyAmountRaw = new BN(String(input.buyAmountLamports));
  } else if (quoteMint === USDC_MINT && quoteDecimals === 6 && solPriceUsd > 0) {
    const usdValue = Number(input.buyAmountLamports) / 1e9 * solPriceUsd;
    buyAmountRaw = new BN(String(Math.max(1, Math.floor(usdValue * 1e6))));
  } else if (input.sellAmountRaw) {
    // Existing position exit: only the curve sell quote is required.
    // Do not fabricate a buy amount in an unknown quote asset.
    buyAmountRaw = null;
  } else {
    throw new Error("Unsupported LaunchLab buy quote mint " + quoteMint +
      " (symbol " + String(mintBInfo.symbol || "unknown") + ")");
  }
  const epochInfo = await connection.getEpochInfo();
  const slot = await connection.getSlot();
  const feeA = mintInfo.extensions?.feeConfig
    ? toTransferFeeConfig(mintInfo, epochInfo.epoch) : undefined;
  const feeB = mintBInfo.extensions?.feeConfig
    ? toTransferFeeConfig(mintBInfo, epochInfo.epoch) : undefined;
  const common = {
    poolInfo,
    protocolFeeRate: poolInfo.configInfo.tradeFeeRate,
    platformFeeRate: platformInfo.feeRate,
    creatorFeeRate: platformInfo.creatorFeeRate,
    curveType: poolInfo.configInfo.curveType,
    shareFeeRate: new BN(0),
    transferFeeConfigA: feeA,
    transferFeeConfigB: feeB,
    slot,
  };
  const buy = buyAmountRaw
    ? Curve.buyExactIn({ ...common, amountB: buyAmountRaw }) : null;
  const buyOut = buy
    ? buy.amountA.amount.sub(buy.amountA.fee ?? new BN(0))
    : new BN(0);
  const sellAmount = input.sellAmountRaw
    ? new BN(String(input.sellAmountRaw)) : buyOut;
  const sell = Curve.sellExactIn({ ...common, amountA: sellAmount });
  const sellOut = sell.amountB;
  let sellOutLamports;
  if (quoteMint === NATIVE_MINT.toBase58()) {
    sellOutLamports = sellOut;
  } else if (quoteMint === USDC_MINT && solPriceUsd > 0) {
    sellOutLamports = new BN(String(Math.max(0, Math.floor(Number(sellOut.toString()) / 1e6 / solPriceUsd * 1e9))));
  } else {
    const apiKey = process.env.JUPITER_API_KEY || "";
    if (!apiKey) throw new Error("Jupiter API key required to value non-SOL LaunchLab exit");
    const url = new URL("https://api.jup.ag/swap/v2/order");
    url.searchParams.set("inputMint", quoteMint);
    url.searchParams.set("outputMint", NATIVE_MINT.toBase58());
    url.searchParams.set("amount", sellOut.toString());
    url.searchParams.set("slippageBps", "500");
    const response = await fetch(url, { headers: { Accept: "application/json", "x-api-key": apiKey } });
    if (!response.ok) throw new Error("Jupiter quote conversion HTTP " + response.status);
    const route = await response.json();
    if (!route || !route.routePlan || !route.outAmount || Number(route.outAmount) <= 0) {
      throw new Error("No Jupiter route from LaunchLab quote asset to SOL");
    }
    sellOutLamports = new BN(String(route.outAmount));
  }
  if ((buyAmountRaw && buyOut.lte(new BN(0))) || sellOut.lte(new BN(0)) || sellOutLamports.lte(new BN(0))) {
    throw new Error("LaunchLab returned a zero buy or sell quote");
  }
  output({
    ok: true,
    venue: "raydium_launchlab_bonding_curve",
    mint: mintA.toBase58(),
    poolId: poolId.toBase58(),
    quoteMint,
    quoteSymbol: String(mintBInfo.symbol || ""),
    quoteDecimals,
    buyAmountLamports: String(input.buyAmountLamports),
    buyAmountQuoteRaw: buyAmountRaw ? buyAmountRaw.toString() : null,
    buyOutRaw: buyOut.toString(),
    sellAmountRaw: sellAmount.toString(),
    sellOutQuoteRaw: sellOut.toString(),
    sellOutLamports: sellOutLamports.toString(),
    slot,
    poolStatus: String(poolInfo.status),
  });
} catch (error) {
  output({ ok: false, error: String(error?.message || "LaunchLab quote failed").slice(0, 240) });
  process.exitCode = 2;
}
