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

const SOL_MINT = "So11111111111111111111111111111111111111112";

async function jupiterQuote(inputMint, outputMint, amountRaw) {
  const url = new URL("https://api.jup.ag/swap/v1/quote");
  url.searchParams.set("inputMint", inputMint);
  url.searchParams.set("outputMint", outputMint);
  url.searchParams.set("amount", String(amountRaw));
  url.searchParams.set("slippageBps", "100");
  const headers = {};
  if (process.env.JUPITER_API_KEY) headers["x-api-key"] = process.env.JUPITER_API_KEY;
  const response = await fetch(url, { headers, signal: AbortSignal.timeout(10000) });
  let body = {};
  try { body = await response.json(); } catch {}
  if (!response.ok || !body.outAmount || !Array.isArray(body.routePlan) || body.routePlan.length === 0) {
    throw new Error("Jupiter quote unavailable for LaunchLab quote-token conversion (HTTP " + response.status + ")");
  }
  return new BN(String(body.outAmount));
}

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
  if (input.action === "metadata") {
    output({ ok: true, quoteMint, quoteSymbol: String(mintBInfo.symbol || ""),
      quoteDecimals, venue: "raydium_launchlab_bonding_curve" });
    process.exit(0);
  }
  const buyAmountRaw = quoteMint === NATIVE_MINT.toBase58()
    ? new BN(String(input.buyAmountLamports))
    : await jupiterQuote(SOL_MINT, quoteMint, input.buyAmountLamports);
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
  const buy = Curve.buyExactIn({ ...common, amountB: buyAmountRaw });
  const buyOut = buy.amountA.amount.sub(buy.amountA.fee ?? new BN(0));
  const sellAmount = input.sellAmountRaw
    ? new BN(String(input.sellAmountRaw)) : buyOut;
  const sell = Curve.sellExactIn({ ...common, amountA: sellAmount });
  const sellOut = sell.amountB;
  const sellOutLamports = quoteMint === NATIVE_MINT.toBase58()
    ? sellOut
    : await jupiterQuote(quoteMint, SOL_MINT, sellOut.toString());
  if (buyOut.lte(new BN(0)) || sellOut.lte(new BN(0)) || sellOutLamports.lte(new BN(0))) {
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
    buyAmountQuoteRaw: buyAmountRaw.toString(),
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
