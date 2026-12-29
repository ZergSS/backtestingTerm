export function errorText(e:unknown){return e instanceof Error?e.message:String(e);}
export async function api<T>(path:string,method='GET',body?:unknown,signal?:AbortSignal):Promise<T>{
  const response=await fetch('/api'+path,{method,signal,headers:body===undefined?undefined:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
  if(!response.ok){const e=await response.json().catch(()=>null);const d=e?.detail;throw Error(typeof d==='string'?d:Array.isArray(d)?d.map((x:{loc?:unknown[];msg?:string})=>[x.loc?.join('.'),x.msg].filter(Boolean).join(': ')).join('\n'):'HTTP '+response.status);}
  if(response.status===204)return undefined as T;
  return response.json();
}
