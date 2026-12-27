import { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createChart, ColorType } from 'lightweight-charts';

type Options = { exchanges: string[]; timeframes: string[] };

function App() {
  const host = useRef<HTMLDivElement>(null);
  const [options, setOptions] = useState<Options>();
  const [status, setStatus] = useState('Подключение к API…');
  useEffect(() => {
    const controller = new AbortController();
    fetch('/api/market/options', {signal: controller.signal})
      .then(r => { if (!r.ok) throw new Error('API'); return r.json(); })
      .then(data => { setOptions(data); setStatus('API подключён. Источники данных ещё не реализованы.'); })
      .catch(() => { if (!controller.signal.aborted) setStatus('API недоступен'); });
    return () => controller.abort();
  }, []);
  useEffect(() => {
    if (!host.current) return;
    const chart = createChart(host.current, {autoSize:true, layout:{background:{type:ColorType.Solid,color:'#111827'},textColor:'#cbd5e1'}});
    return () => chart.remove();
  }, []);
  return <main style={{background:'#111827',color:'#e5e7eb',minHeight:'100vh',fontFamily:'system-ui',padding:20,boxSizing:'border-box'}}>
    <h1>backtestingTerm</h1>
    <div style={{display:'flex',gap:12,alignItems:'center'}}>
      <label>Биржа <select disabled={!options}>{options?.exchanges.map(x=><option key={x}>{x}</option>)}</select></label>
      <label>Таймфрейм <select disabled={!options}>{options?.timeframes.map(x=><option key={x}>{x}</option>)}</select></label>
    </div>
    <p role="status">{status}</p>
    <div ref={host} style={{height:'65vh',border:'1px solid #374151'}} />
  </main>;
}
createRoot(document.getElementById('root')!).render(<App/>);
