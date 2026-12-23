// A local event study uses observed bars only, without forwarding price data to the model.
export type Bar = { symbol:string, ms:number, day:string, price:number, volume:number, benchmark:number|null }
export function parseBars(text:string): Bar[] {
  const rows = text.trim().split(/\r?\n/)
  if (rows.length>50001) throw new Error('最多读取 50,000 条行情')
  if(!/^symbol,time,price,volume(,benchmark)?$/.test(rows.shift()?.trim()??'')) throw new Error('请检查 CSV 表头')
  const seen=new Set<string>()
  return rows.filter(v=>v.trim()).map((v,i)=>{
    const [symbol,time,p,q,b,...extra]=v.split(',').map(s=>s.trim())
    const ms=Date.parse(time?.replace(' ','T')+'+08:00')
    const price=Number(p), volume=Number(q), benchmark=b?Number(b):null
    if(!/^\d{6}$/.test(symbol) || !/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/.test(time) ||
       !Number.isFinite(ms) || new Date(ms+28800000).toISOString().slice(0,19)!==time.replace(' ','T') ||
       !q || !Number.isFinite(price) || price<=0 || !Number.isFinite(volume) || volume<0 || extra.length ||
       (benchmark!=null && (!Number.isFinite(benchmark)||benchmark<=0))) throw new Error('第 '+(i+2)+' 行格式或数值无效')
    const key=symbol+time
    if(seen.has(key)) throw new Error('存在重复时间点 '+key)
    seen.add(key)
    return {symbol,ms,day:time.slice(0,10),price,volume,benchmark}
  }).sort((a,b)=>a.ms-b.ms)
}
export function replay(bars: Bar[], symbol:string, asOf:string, costBps:number) {
  if(!Number.isFinite(costBps)||costBps<0||costBps>500) throw new Error('单边成本需在 0 至 500 个基点之间')
  const start=Date.parse(asOf)
  if(!Number.isFinite(start)) throw new Error('缺少快照时间')
  const rows=bars.filter(b=>b.symbol===symbol && b.volume>0 && b.ms>start)
  const entry=rows[0]
  if(!entry) throw new Error('没有快照之后的有效行情')
  const exit=rows.find(b=>b.day>entry.day)
  const cost=costBps/10000
  const returns=(b:Bar)=>b.price/entry.price-1
  let peak=entry.price, drawdown=0
  for(const b of rows){
    if(exit && b.ms>exit.ms) break
    peak=Math.max(peak,b.price)
    drawdown=Math.min(drawdown,b.price/peak-1)
  }
  const reaction=[5,15,30].map(min=>{
    const end=start+min*60000
    const b=rows.find(r=>r.ms>=end && r.ms<=end+60000 && r.day===entry.day && r.ms>entry.ms)
    const move=b && entry.ms<=start+60000 ? returns(b):null
    const benchmark=b?.benchmark && entry.benchmark ? b.benchmark/entry.benchmark-1:null
    return { min, move, excess:move!=null && benchmark!=null ? move-benchmark:null }
  })
  return {entry,exit,drawdown,reaction,net:exit?exit.price*(1-cost)/(entry.price*(1+cost))-1:null}
}
