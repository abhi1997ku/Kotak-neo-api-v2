export const roundMoney = (amount: number) => Math.round(amount * 100) / 100 || 0;

export function optionTradeCharges(grossPnl: number, buyPrice: number, sellPrice: number, quantity: number) {
  const buy = buyPrice * quantity;
  const sell = sellPrice * quantity;
  const turnover = buy + sell;
  const brokeragePerOrder = 20;
  const brokerage = 2 * brokeragePerOrder; // One buy and one sell.
  const stt = sell * 0.0015;
  const exchange = turnover * 0.0003553; // NSE equity options, including IPFT.
  const sebi = turnover * 0.000001;
  const stamp = buy * 0.00003;
  const gst = 0.18 * (brokerage + exchange + sebi);
  const total = roundMoney(brokerage + stt + exchange + sebi + stamp + gst);
  return { brokerage, stt, exchange, sebi, stamp, gst, total, net: roundMoney(grossPnl - total) };
}
