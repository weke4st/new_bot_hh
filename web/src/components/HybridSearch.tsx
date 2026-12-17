import { useState } from "react";
import { suggestRoles } from "../api";
import type { Hybrid } from "../types";

const modes = {
  strict: ["Строгий", "Только основные должности и их синонимы в заголовке."],
  balanced: ["Сбалансированный", "Основные и выбранные смежные должности в заголовке."],
  extended: ["Расширенный", "Поиск также по описанию. ИИ проверяет соответствие резюме."],
} as const;
const field = "mt-1 w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-2.5 text-white";
const button = "rounded-lg border border-blue-500/60 bg-blue-500/10 text-blue-200 px-3 py-2 disabled:opacity-50";

export function HybridSearch({value: h, query, change}: {
  value: Hybrid; query: string; change: (next: Hybrid) => void;
}) {
  const [choices, setChoices] = useState<string[]>(h.related);
  const [custom, setCustom] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const patch = (updates: Partial<Hybrid>) => change({...h, ...updates});
  const suggest = async () => {
    setBusy(true);
    setMessage("");
    try {
      const roles = await suggestRoles(query);
      setChoices(old => [...new Set([...old, ...roles])]);
      setMessage("Отметьте подходящие варианты и сохраните настройки.");
    } catch (e) {
      setMessage((e as Error).message);
    } finally { setBusy(false); }
  };
  const add = () => {
    const roles = custom.split(",").map(x => x.trim()).filter(Boolean);
    const selected = [...new Set([...h.related, ...roles])];
    if (selected.length > 20 || roles.some(x => x.length > 90)) {
      setMessage("Можно выбрать до 20 должностей, до 90 символов каждая.");
      return;
    }
    setChoices([...new Set([...choices, ...roles])]);
    patch({related: selected});
    setCustom("");
  };
  return <div className="sm:col-span-2 space-y-5 text-slate-200">
    <fieldset>
      <legend className="font-medium mb-2">Формат работы</legend>
      <div className="flex gap-6">
        {(["remote","hybrid"] as const).map(f => <label key={f}>
          <input type="checkbox" className="mr-2" checked={h.formats.includes(f)}
            disabled={h.formats.length === 1 && h.formats.includes(f)}
            onChange={e => patch({formats: e.target.checked ? [...h.formats,f] : h.formats.filter(x=>x!==f)})}/>
          {f==="remote" ? "Удалённо" : "Гибрид"}
        </label>)}
      </div>
      <p className="mt-1 text-slate-400 text-xs">Достаточно одного выбранного формата. Только офис и вакансии без формата пропускаются.</p>
    </fieldset>
    <div className="grid md:grid-cols-3 gap-2">
      {(Object.keys(modes) as Hybrid["mode"][]).map(mode =>
        <button type="button" key={mode} aria-pressed={h.mode===mode}
          onClick={()=>patch({mode, use_ai: mode==="extended" || h.use_ai})}
          className={"text-left border rounded-xl p-3 " + (h.mode===mode ? "border-blue-400 bg-blue-500/10" : "border-slate-700")}>
          <span className="block font-medium">{modes[mode][0]}</span>
          <span className="text-xs text-slate-400">{modes[mode][1]}</span>
        </button>)}
    </div>
    {h.mode!=="strict" && <div className="space-y-2">
      <div className="flex items-center justify-between flex-wrap gap-2">
        <span>Смежные должности · {h.related.length}/20</span>
        <button type="button" disabled={busy || !query.trim()} onClick={suggest} className={button}>
          {busy ? "Подбираем…" : "Подобрать с GigaChat"}
        </button>
      </div>
      <p className="text-xs text-slate-400">Для подбора GigaChat получит основные должности и сохранённое резюме. В поиск попадут только отмеченные варианты.</p>
      {message && <p role="status" className="text-blue-200">{message}</p>}
      <div className="flex flex-wrap gap-2">{choices.map(r => <label key={r} className="bg-slate-900 rounded-lg p-2">
        <input type="checkbox" className="mr-2" checked={h.related.includes(r)}
          disabled={h.related.length>=20 && !h.related.includes(r)}
          onChange={e=>patch({related:e.target.checked ? [...h.related,r] : h.related.filter(x=>x!==r)})}/>{r}
      </label>)}</div>
      <div className="flex gap-2">
        <input value={custom} aria-label="Свои смежные должности" placeholder="Свои варианты через запятую"
          className={field} onChange={e=>setCustom(e.target.value)}
          onKeyDown={e=>{if(e.key==="Enter"){e.preventDefault();add();}}}/>
        <button type="button" disabled={!custom.trim()} className={button} onClick={add}>Добавить</button>
      </div>
    </div>}
    <div className="grid sm:grid-cols-2 gap-3">
      {(["required","excluded"] as const).map(k=><label key={k}>
        {k==="required" ? "Обязательные навыки" : "Стоп-слова"}
        <input className={field} value={h[k].join(",")} onChange={e=>patch({[k]:e.target.value.split(",")})}
          placeholder={k==="required" ? "Linux, Docker" : "Вахта, стажировка"}/>
        <span className="text-xs text-slate-400">{k==="required" ? "Нужны все фразы" : "Исключить при любой фразе"} в названии или описании. Через запятую.</span>
      </label>)}
    </div>
    <label className="block"><input type="checkbox" checked={h.use_ai} disabled={h.mode==="extended"}
      onChange={e=>patch({use_ai:e.target.checked})}/> Оценивать соответствие резюме через GigaChat</label>
    {h.use_ai ? <label className="block">Минимальное соответствие <b className="text-blue-300">{h.threshold}%</b>
      <input type="range" min={0} max={100} value={h.threshold} className="w-full mt-2 accent-blue-500"
        onChange={e=>patch({threshold:Number(e.target.value)})}/>
      <span className="text-slate-400 text-xs">При оценке ниже порога или ошибке ИИ отклика не будет.</span>
    </label> : <p className="text-amber-300 text-xs">Без оценки ИИ отбор идёт только по локальным фильтрам. Порог отключён. Письма по-прежнему генерирует ИИ.</p>}
    <label className="block"><input type="checkbox" checked={h.show_reasons}
      onChange={e=>patch({show_reasons:e.target.checked})}/> Показывать пояснения в аналитике</label>
  </div>;
}
