import test from 'node:test';
import assert from 'node:assert/strict';
import {metricLabels} from '../src/metric-labels.ts';

test('all displayed metric labels start with Russian and contain English equivalents',()=>{
  for(const [key,label] of Object.entries(metricLabels)) {
    assert.match(label,/^[А-ЯЁа-яё]/u,key);
    assert.match(label,/\([^)]*[A-Za-z][^)]*\)/u,key);
  }
  for(const key of ['final_equity','equity_change','return_pct','closed_execution_count','win_rate','profit_factor','max_drawdown_pct','total_commissions','trade_count','net_profit','commissions','expectancy','sharpe_ratio','sortino_ratio','payoff_ratio','recovery_factor','net_pnl'])
    assert.ok(metricLabels[key],key);
  assert.notEqual(metricLabels.max_drawdown,metricLabels.max_drawdown_pct);
  assert.notEqual(metricLabels.closed_execution_count,metricLabels.open_position_count);
});
