import { Connection, Keypair, PublicKey } from "@solana/web3.js";
import { NATIVE_MINT } from "@solana/spl-token";
import bs58 from "bs58";
import BN from "bn.js";
import { Raydium, LAUNCHPAD_PROGRAM, PlatformConfig, Curve, TxVersion, toTransferFeeConfig } from "@raydium-io/raydium-sdk-v2";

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
  process.stdin.on("end", () => { try { resolve(JSON.parse(data)); } catch (e) { reject(e); } });
});
const output = value => process.stdout.write(JSON.stringify(value));
let submissionStarted = false;

try {
  if (!["buy", "sell"].includes(input.action)) throw new Error("Unsupported LaunchLab action");
  const rpcUrl = process.env.SOLANA_RPC_URL || "";
  if (!rpcUrl.startsWith("https://")) throw new Error("HTTPS RPC is required");
  const secret = (process.env.RAYDIUM_WALLET_PRIVATE_KEY || process.env.PUMP_FUN_WALLET_PRIVATE_KEY || "").trim();
  const address = (process.env.RAYDIUM_WALLET_ADDRESS || process.env.PUMP_FUN_WALLET_ADDRESS || "").trim();
  if (!secret || !address) throw new Error("Dedicated wallet credentials unavailable");
  const owner = Keypair.fromSecretKey(bs58.decode(secret));
  if (owner.publicKey.toBase58() !== address) throw new Error("Wallet key/address mismatch");
  const mintA = new PublicKey(input.mint);
  const poolId = new PublicKey(input.poolId);
  const connection = throttleRpc(new Connection(rpcUrl, "confirmed"));
  const raydium = await Raydium.load({ owner, connection, cluster: "mainnet", disableFeatureCheck: true, blockhashCommitment: "confirmed" });
  const poolInfo = await raydium.launchpad.getRpcPoolInfo({ poolId });
  if (!poolInfo || !poolInfo.configInfo) throw new Error("LaunchLab bonding-curve pool unavailable");
  const platformAccount = await connection.getAccountInfo(poolInfo.platformId);
  if (!platformAccount) throw new Error("LaunchLab platform config unavailable");
  const platformInfo = PlatformConfig.decode(platformAccount.data);
  const mintInfo = await raydium.token.getTokenInfo(mintA);
  const mintBInfo = await raydium.token.getTokenInfo(poolInfo.mintB);
  const quoteMint = String(poolInfo.mintB);
  const quoteDecimals = Number(mintBInfo.decimals);
  const solPriceUsd = Number(input.solPriceUsd || 0);
  if (quoteMint !== NATIVE_MINT.toBase58() &&
      !(quoteMint === USDC_MINT && quoteDecimals === 6 && solPriceUsd > 0)) {
    throw new Error("Unsupported LaunchLab quote mint " + quoteMint + "; no transaction sent");
  }
  const epochInfo = await connection.getEpochInfo();
  const feeA = mintInfo.extensions?.feeConfig ? toTransferFeeConfig(mintInfo, epochInfo.epoch) : undefined;
  const feeB = mintBInfo.extensions?.feeConfig ? toTransferFeeConfig(mintBInfo, epochInfo.epoch) : undefined;
  const common = {
    poolInfo, protocolFeeRate: poolInfo.configInfo.tradeFeeRate,
    platformFeeRate: platformInfo.feeRate, creatorFeeRate: platformInfo.creatorFeeRate,
    curveType: poolInfo.configInfo.curveType, shareFeeRate: new BN(0),
    transferFeeConfigA: feeA, transferFeeConfigB: feeB, slot: await connection.getSlot(),
  };
  if (input.action === "buy") {
    const amountSolLamports = new BN(String(input.amountLamports));
    if (amountSolLamports.lte(new BN(0))) throw new Error("Buy amount must be positive");
    const amount = quoteMint === NATIVE_MINT.toBase58()
      ? amountSolLamports
      : new BN(String(Math.max(1, Math.floor(Number(amountSolLamports.toString()) / 1e9 * solPriceUsd * 1e6))));
    const buyQuote = Curve.buyExactIn({ ...common, amountB: amount });
    const expectedTokens = buyQuote.amountA.amount.sub(buyQuote.amountA.fee ?? new BN(0));
    const sellQuote = Curve.sellExactIn({ ...common, amountA: expectedTokens });
    const expectedSol = sellQuote.amountB;
    if (expectedTokens.lte(new BN(0)) || expectedSol.lte(new BN(0))) throw new Error("LaunchLab round-trip quote unavailable");
    if (expectedSol.mul(new BN(100)).lt(amount.mul(new BN(85)))) throw new Error("LaunchLab round-trip loss exceeds 15%; buy blocked");
    const { execute, extInfo } = await raydium.launchpad.buyToken({
      programId: LAUNCHPAD_PROGRAM, mintA, mintAProgram: new PublicKey(mintInfo.programId),
      mintB: poolInfo.mintB, mintBProgram: new PublicKey(mintBInfo.programId),
      poolInfo, configInfo: poolInfo.configInfo, platformFeeRate: platformInfo.feeRate,
      transferFeeConfigB: feeB,
      buyAmount: amount, slippage: new BN(500), txVersion: TxVersion.V0,
    });
    submissionStarted = true;
    submissionStarted = true;
    const result = await execute({ sendAndConfirm: true });
    if (!result?.txId) throw new Error("LaunchLab buy was not confirmed");
    output({ ok: true, action: "buy", signature: result.txId, expectedTokenOutRaw: expectedTokens.toString(), sdkExpectedTokenOut: String(extInfo?.decimalOutAmount ?? "") });
  } else {
    const amount = new BN(String(input.sellAmountRaw));
    if (amount.lte(new BN(0))) throw new Error("Sell amount must be positive");
    const sellQuote = Curve.sellExactIn({ ...common, amountA: amount });
    if (sellQuote.amountB.lte(new BN(0))) throw new Error("LaunchLab sell quote unavailable");
    const expectedSolOutLamports = quoteMint === NATIVE_MINT.toBase58()
      ? sellQuote.amountB
      : new BN(String(Math.max(0, Math.floor(Number(sellQuote.amountB.toString()) / 1e6 / solPriceUsd * 1e9))));
    const { execute } = await raydium.launchpad.sellToken({
      programId: LAUNCHPAD_PROGRAM, mintA, mintAProgram: new PublicKey(mintInfo.programId),
      mintB: poolInfo.mintB, mintBProgram: new PublicKey(mintBInfo.programId),
      poolInfo, configInfo: poolInfo.configInfo, platformFeeRate: platformInfo.feeRate,
      transferFeeConfigB: feeB,
      sellAmount: amount, slippage: new BN(500), txVersion: TxVersion.V0,
    });
    const result = await execute({ sendAndConfirm: true });
    if (!result?.txId) throw new Error("LaunchLab sell was not confirmed");
    output({ ok: true, action: "sell", signature: result.txId, expectedSolOutLamports: expectedSolOutLamports.toString() });
  }
} catch (error) {
  output({ ok: false, submitted: submissionStarted, error: String(error?.message || "LaunchLab trade failed").slice(0, 240) });
  process.exitCode = 2;
}
