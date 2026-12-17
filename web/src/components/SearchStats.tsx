import { useEffect, useState } from "react";
import { screeningStats } from "../api";
import type { Period, ScreeningStats } from "../types";

const labels: Record<string,string> = {
  passed:"Прошли отбор", title:"Должность", excluded:"Стоп-слова", skills:"Не все навыки",
  low:"Ниже порога", format:"Другой формат", format_unknown:"Формат неизвестен",
  error:"Нужна проверка", already:"Уже откликались",
};

export function SearchStats({period}: {period: Period}) {
  const [data,setData] = useState<ScreeningStats>();
  const [error,setError] = useState(false);
  useEffect(()=>{
    let active = true;
    setData(undefined);
    setError(false);
    const refresh = () => screeningStats(period).then(d=>{
      if(active){setData(d);setError(false);}
    }).catch(()=>{if(active)setError(true);});
    refresh();
    const timer = setInterval(refresh, 30000);
    return ()=>{active=false;clearInterval(timer);};
  },[period]);
  const counts=data?.counts ?? {};
  return <section className="bg-slate-800/80 border border-slate-700 rounded-xl p-5 space-y-3">
    <h2 className="text-white font-semibold">Отбор вакансий{data && " · "+data.total}</h2>
    <p className="text-xs text-slate-400">Последнее решение по каждой вакансии за выбранный период. Отправленные отклики учитываются отдельно.</p>
    {error && <p className="text-amber-300 text-sm">Не удалось обновить статистику поиска.</p>}
    {data?.total===0 && <p className="text-sm text-slate-300">Пока нет проверенных вакансий.</p>}
    {data && data.total>0 && <>
      <div className="flex flex-wrap gap-2 text-sm">
        {Object.keys(labels).filter(k=>counts[k] || k==="passed").map(k=>
          <span key={k} className={"rounded-lg p-2 "+(k==="passed" ? "text-emerald-300 bg-emerald-500/10" : "text-slate-300 bg-slate-900")}>
            {labels[k]} <b>{counts[k] ?? 0}</b>
          </span>)}
      </div>
      <details>
        <summary className="text-blue-300 text-sm cursor-pointer">Последние решения ({data.recent.length})</summary>
        <div className="max-h-96 overflow-auto mt-3 divide-y divide-slate-700">
          {data.recent.map(r=><div key={r.id} className="py-3 text-sm">
            <div className="flex flex-wrap justify-between gap-2">
              <a className="text-white hover:underline" href={"https://hh.ru/vacancy/"+encodeURIComponent(r.id)} target="_blank" rel="noreferrer">{r.title}</a>
              <span className="text-blue-200">{labels[r.category]} {r.score!==null && `· ${r.score}% при пороге ${r.threshold}%`}</span>
            </div>
            {r.reason && <p className="text-slate-400 text-xs mt-1">{r.reason}</p>}
          </div>)}
        </div>
      </details>
    </>}
  </section>;
}
