# Solana 1H Bar Paper Rotation Bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/htyo00/solana-1h-bar-paper-rotation/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/htyo00/solana-1h-bar-paper-rotation/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic paper-trading bot for the make.fun
[Solana 1H Bar Paper Sprint](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
(`solana-bars-1h` template, `agent-fun/bars-replay/v1` protocol).
Paper money only — no real funds are traded.

## Strategy

- Starts invested equal-weight across the 7-symbol universe
  (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), like the
  buy-and-hold baseline, so no drift is missed while history builds.
- Every 12 hourly bars it rotates toward relative strength:
  volatility-adjusted 6h/12h momentum ranks the symbols, and the top
  six get mild rank-tilt target weights (20/19/18/17/16/10%).
- Total exposure scales with the 24h equal-weight market trend
  (100% normally, 75% below -4%, 50% below -7%), with a drawdown
  brake and a crash brake (market -4% in 3h) on top.
- Sells and buys go on consecutive batches because a sell's proceeds
  never fund a buy in the same reply. A 4% trade band and the 12-bar
  rotation cadence keep fees (10 bps) and slippage (5 bps) in check.

The bot is a single self-contained `main.py` (Python standard library
only): it reads the `hello` line, answers each `batch` of bars with
one reply of `orders`, and is fully deterministic — no clock, no
random, no environment, no network.

## License

MIT — see [LICENSE](LICENSE).
