import type {OptimizationForm} from './optimization-model';

export function HoldoutSelectionFields({form,onChange}:{
  form:Pick<OptimizationForm,"pareto"|"holdoutStart"|"walkForward"|"holdoutSelection"|"holdoutMaxDrawdown">;
  onChange:(part:Pick<OptimizationForm,"holdoutSelection"|"holdoutMaxDrawdown">)=>void;
}){
  if(!form.holdoutStart&&!form.walkForward)return null;
  return <div className="sw-fields">
    {form.pareto&&<label>Отбор кандидата IS<select value={form.holdoutSelection??"primary"} onChange={e=>onChange({holdoutSelection:e.target.value as "primary"|"pareto_min_drawdown"})}><option value="primary">Максимум доходности</option><option value="pareto_min_drawdown">Минимум просадки на фронте Pareto</option></select></label>}
    <label>Макс. просадка IS, % (необязательно)<input type="number" min={0} max={100} step="any" value={form.holdoutMaxDrawdown??""} onChange={e=>onChange({holdoutMaxDrawdown:e.target.value})}/></label>
    <p className="sw-note">Выбирается один кандидат только по IS. Если никто не проходит фильтры, OOS пропускается. Метрики OOS не участвуют в отборе.</p>
  </div>;
}
