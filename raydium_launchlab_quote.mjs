import { Connection, PublicKey } from "@solana/web3.js";
import { NATIVE_MINT } from "@solana/spl-token";
import BN from "bn.js";
import {
  Raydium, LAUNCHPAD_PROGRAM, PlatformConfig, Curve, toTransferFeeConfig,
} from "@raydium-io/raydium-sdk-v2";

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
  const connection = new Connection(rpcUrl, "confirmed");
  const raydium = await Raydium.load({
    owner: new PublicKey("11111111111111111111111111111111"),
    connection,
    cluster: "mainnet",
    disableFeatureCheck: true,
    blockhashCommitment: "confirmed",
  });
  const poolInfo = await raydium.launchpad.getRpcPoolInfo({ poolId });
  if (!poolInfo || !poolInfo.configInfo) throw new Error("LaunchLab curve pool unavailable");
  if (String(poolInfo.mintB) !== NATIVE_MINT.toBase58()) {
    throw new Error("LaunchLab pool quote mint is not native SOL");
  }
  const platformAccount = await connection.getAccountInfo(poolInfo.platformId);
  if (!platformAccount) throw new Error("LaunchLab platform config unavailable");
  const platformInfo = PlatformConfig.decode(platformAccount.data);
  const mintInfo = await raydium.token.getTokenInfo(mintA);
  const mintBInfo = await raydium.token.getTokenInfo(poolInfo.mintB);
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
  const buyAmount = new BN(String(input.buyAmountLamports));
  const buy = Curve.buyExactIn({ ...common, amountB: buyAmount });
  const buyOut = buy.amountA.amount.sub(buy.amountA.fee ?? new BN(0));
  const sellAmount = input.sellAmountRaw
    ? new BN(String(input.sellAmountRaw)) : buyOut;
  const sell = Curve.sellExactIn({ ...common, amountA: sellAmount });
  const sellOut = sell.amountB;
  if (buyOut.lte(new BN(0)) || sellOut.lte(new BN(0))) {
    throw new Error("LaunchLab returned a zero buy or sell quote");
  }
  output({
    ok: true,
    venue: "raydium_launchlab_bonding_curve",
    mint: mintA.toBase58(),
    poolId: poolId.toBase58(),
    quoteMint: String(poolInfo.mintB),
    buyAmountLamports: buyAmount.toString(),
    buyOutRaw: buyOut.toString(),
    sellAmountRaw: sellAmount.toString(),
    sellOutLamports: sellOut.toString(),
    slot,
    poolStatus: String(poolInfo.status),
  });
} catch (error) {
  output({ ok: false, error: String(error?.message || "LaunchLab quote failed").slice(0, 240) });
  process.exitCode = 2;
}
