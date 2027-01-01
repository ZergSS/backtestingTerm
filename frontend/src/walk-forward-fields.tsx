import type {WalkForwardForm} from './optimization-model';

export function WalkForwardFields({value,onChange,onAuto}:{value?:WalkForwardForm;onChange:(value:WalkForwardForm|undefined)=>void;onAuto?:()=>void}){
  const patch=(part:Partial<WalkForwardForm>)=>value&&onChange({...value,...part});
  return <section>
    <label className="sw-check"><input type="checkbox" checked={!!value} onChange={e=>onChange(e.target.checked?{trainHours:"720",testHours:"168",mode:"rolling"}:undefined)}/>Walk-Forward Analysis</label>
    {value&&<><div className="sw-fields">
      <label>Обучение (IS), часов<input type="number" min={1} max={17544} value={value.trainHours} onChange={e=>patch({trainHours:e.target.value})}/></label>
      <label>Проверка (OOS), часов<input type="number" min={1} max={17544} value={value.testHours} onChange={e=>patch({testHours:e.target.value})}/></label>
      <label>Окно<select value={value.mode} onChange={e=>patch({mode:e.target.value as WalkForwardForm["mode"]})}><option value="rolling">Скользящее (Rolling)</option><option value="expanding">Расширяющееся (Expanding)</option></select></label>
    {onAuto&&<button type="button" className="secondary" onClick={onAuto}>Авто: до 4 контрольных окон</button>}</div><p className="sw-note">Шаг равен длительности проверки. 2–16 непересекающихся контрольных окон; неполный хвост не тестируется.</p></>}
  </section>;
}
