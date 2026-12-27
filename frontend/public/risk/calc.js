(function (root) {
  function num(v) {
    var n = typeof v === "number" ? v : parseFloat(String(v).replace(",", "."));
    return isFinite(n) ? n : 0;
  }

  function side(dir, base, sl, tp) {
    var nominal = base.nominal;
    var sign = dir === "long" ? 1 : -1;
    var entryFee = nominal * base.entryFee / 100;
    var slFee = entryFee + nominal * (1 - sign * sl / 100) * base.slFee / 100;
    var tpFee = entryFee + nominal * (1 + sign * tp / 100) * base.tpFee / 100;
    var loss = nominal * sl / 100 + slFee;
    var profit = nominal * tp / 100 - tpFee;
    var reserve = nominal * (1 - sign / base.leverage) * base.taker / 100;
    var cost = base.margin + base.extra + entryFee + reserve;
    var mmr = base.mmr / 100;
    var ratio = nominal > 0 && base.leverage >= 1 && mmr >= 0 && mmr < 1
      ? (1 - sign * (1 / base.leverage + (base.extra / (1 - sign * base.taker / 100) + base.deduction) / nominal)) / (1 - sign * mmr)
      : null;
    var r = {
      nominal: nominal,
      leverage: base.leverage,
      margin: base.margin,
      sl: sl,
      tp: tp,
      fees: slFee, slFee: slFee, tpFee: tpFee, entryFee: entryFee, reserve: reserve, cost: cost, free: base.deposit - cost,
      loss: loss,
      profit: profit,
      riskPct: base.deposit > 0 ? loss / base.deposit * 100 : 0,
      profitPct: base.deposit > 0 ? profit / base.deposit * 100 : 0,
      lossOfMarginPct: base.margin > 0 ? loss / base.margin * 100 : 0,
      rr: loss > 0 ? profit / loss : 0,
      liqPct: ratio === null || ratio <= 0 ? null : sign * (1 - ratio) * 100,
      slPrice: null,
      tpPrice: null,
      liqPrice: null,
      warnings: []
    };
    if (base.entry > 0) {
      r.slPrice = base.entry * (1 - sign * sl / 100);
      r.tpPrice = base.entry * (1 + sign * tp / 100);
      r.liqPrice = ratio !== null && ratio > 0 ? base.entry * ratio : null;
      r.bankruptcyPrice = base.entry * (1 - sign / base.leverage);
    }
    if (r.liqPct !== null && sl >= r.liqPct) {
      r.warnings.push("SL дальше примерной ликвидации (" + fmt(r.liqPct) + "%)");
    }
    if (cost > base.deposit) r.warnings.push("Недостаточно средств с учётом комиссий и резерва");
    return r;
  }

  function compute(input) {
    var deposit = num(input.deposit);
    var leverage = num(input.leverage);
    var amount = num(input.amount);
    var abs = input.amountUnit === "pct" ? deposit * amount / 100 : amount;
    var nominal, margin;
    if (input.model === "margin") {
      margin = abs;
      nominal = margin * leverage;
    } else {
      nominal = abs;
      margin = leverage > 0 ? nominal / leverage : 0;
    }
    var base = {
      deposit: deposit,
      leverage: leverage,
      nominal: nominal,
      margin: margin,
      entry: num(input.entry),
      entryFee: num(input.entryFee ?? input.feePct ?? 0.09),
      slFee: num(input.slFee ?? input.feePct ?? 0.09),
      tpFee: num(input.tpFee ?? input.feePct ?? 0.09),
      taker: num(input.taker ?? 0.09),
      mmr: num(input.mmr ?? 0.5),
      extra: num(input.extra),
      deduction: num(input.deduction)
    };
    var longSl = num(input.longSl), longTp = num(input.longTp);
    var shortSl = input.linked ? longSl : num(input.shortSl);
    var shortTp = input.linked ? longTp : num(input.shortTp);
    var common = [];
    if (leverage < 1) common.push("Плечо должно быть не меньше 1");
    if (deposit <= 0) common.push("Депозит должен быть больше 0");
    if (margin > deposit && deposit > 0) common.push("Маржа больше депозита: не хватит средств");
    return {
      deposit: deposit,
      nominal: nominal,
      margin: margin,
      marginPct: deposit > 0 ? margin / deposit * 100 : 0,
      nominalPct: deposit > 0 ? nominal / deposit * 100 : 0,
      warnings: common,
      long: side("long", base, longSl, longTp),
      short: side("short", base, shortSl, shortTp)
    };
  }

  function fmt(n, digits) {
    if (n === null || n === undefined || !isFinite(n)) return "—";
    var d = digits === undefined ? 2 : digits;
    var s = (Math.round(n * Math.pow(10, d)) / Math.pow(10, d)).toFixed(d);
    s = s.replace(/\.?0+$/, "");
    if (s === "-0") s = "0";
    var parts = s.split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, " ");
    return parts.join(",");
  }

  var api = { compute: compute, fmt: fmt };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.RiskCalc = api;
})(this);
