import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import {prepare,parseTime,solve,conflict,issues,sum,stats,defaults,setPeriods} from './web/scheduler.js'
import {calendar} from './web/exporter.js'
import {layout,miniature} from './web/timetable.js'

const course=(id,key,weeks,day='一',examTime='',extra={})=>prepare({class_id:id,course_number:key,
  course_name:key,teacher:id,credit:'2',time_place:`${weeks}周 星期${day} 第3节-第4节 广州,`,examTime,...extra})
const a=course('1','甲','1-8'),b=course('2','乙','9-17'),c=course('3','丙','8-16')
test('week intersection, weekends, odd/even, multiple meetings',()=>{
  assert.equal(conflict(a,b),'')
  assert.equal(conflict(a,c),'撞课')
  assert.equal(conflict(c,b),'撞课')
  const sat=course('4','丁','1-8','六')
  assert.equal(layout([a,sat]).n,7)
  assert.equal(layout([a,b]).events[0].width,2)
  assert.equal(parseTime('1-16周(单) 星期日 第1节-第2节，3-16周 星期三 第4节')[0].weeks.length,8)
  assert.equal(parseTime(a.time_place+b.time_place).length,2)
  // scanner.py 统一备用时间格式兼容 parseTime
  const fallbackSlots=parseTime('1-16周 星期一 第3节-第4节')
  assert.equal(fallbackSlots.length,1)
  assert.equal(fallbackSlots[0].day,0)
  assert.equal(fallbackSlots[0].start,3)
  assert.equal(fallbackSlots[0].end,4)
})
test('exam intervals use half-open boundaries',()=>{
  const exam=t=>`2027-06-10 ${t}(星期四)`
  const x=course('4','甲','1','一',exam('10:00-11:00'))
  assert.equal(conflict(x,course('5','乙','1','五',exam('10:30-12:00'))),'撞考')
  assert.equal(conflict(x,course('5','乙','1','五',exam('11:00-13:00'))),'')
})
test('backups, hard locks, fixed courses, blacklist and credit cap',()=>{
  const pool=[a,b,course('3','甲','9-17'),course('4','甲','1-8','五'),course('5','甲','1','二')]
  const opts={required:['甲'],fixed:[b],stars:['1']}
  const r=solve(pool,opts)
  assert.equal(r.top.length,3)
  assert.deepEqual(r.top[0].groups[0],['1','4','5'])
  assert.equal(solve(pool,{...opts,locks:1<<12,banned:['5']}).top.length,1)
  assert.equal(solve(pool,{...opts,fixed:[{...b,credits:21}]}).top.length,0)
})
test('TYKC sport type, per-week streak, score cap <= 100, same-teacher backup & weekend miniature',()=>{
  // TYKC 归类为体育课
  const ty=prepare({class_id:'901',course_number:'PE01',course_name:'网球专项',teacher:'张教练',
    credit:'1',teaching_class_type:'TYKC',time_place:'1-16周 星期三 第5节-第6节'})
  assert.equal(ty.type,'体育')
  assert.equal(ty.tone,4)

  // stats() 按周次掩码判断连堂：不同周次的 1-2 节与 3-4 节不构成连堂
  const w1=prepare({class_id:'10',course_number:'K1',course_name:'K1',teacher:'T1',credit:'2',time_place:'1-8周 星期一 第1节-第2节'})
  const w2=prepare({class_id:'11',course_number:'K2',course_name:'K2',teacher:'T2',credit:'2',time_place:'9-16周 星期一 第3节-第4节'})
  assert.equal(stats([w1,w2]).long,0)
  const w3=prepare({class_id:'12',course_number:'K3',course_name:'K3',teacher:'T3',credit:'2',time_place:'1-8周 星期一 第3节-第4节'})
  assert.equal(stats([w1,w3]).long,1)

  // solve() 分数截断至 <= 100，不因全天空闲重复计分超 100；同老师不同时段纳入备选链
  const sameT1=prepare({class_id:'20',course_number:'CS1',course_name:'算法',teacher:'王老师',credit:'2',time_place:'1-16周 星期二 第3节-第4节'})
  const sameT2=prepare({class_id:'21',course_number:'CS1',course_name:'算法',teacher:'王老师',credit:'2',time_place:'1-16周 星期四 第3节-第4节'})
  const res=solve([sameT1,sameT2],{required:['CS1'],weights:[100,100,100,100,100]})
  assert.ok(res.top.length>=1)
  assert.ok(res.top[0].score<=100,'score must not exceed 100')
  assert.deepEqual(res.top[0].groups[0].slice().sort(),['20','21'])

  // miniature() 在存在周末课时渲染周六/周日
  assert.ok(!miniature([sameT1]).includes('周六'))
  const sun=course('30','周末课','1-8','日')
  const miniHtml=miniature([sameT1,sun])
  assert.ok(miniHtml.includes('周六') && miniHtml.includes('周日'))

  // onlyOpen 过滤已满教学班，且 tone 按课程类型映射无硬编码课名正则
  const fullCls=prepare({class_id:'40',course_number:'OPT1',course_name:'实验网络课',teacher:'甲',credit:'2',selected:'50',capacity:'50',teaching_class_type:'FANKC',time_place:'1-16周 星期一 第1节-第2节'})
  const openCls=prepare({class_id:'41',course_number:'OPT1',course_name:'实验网络课',teacher:'乙',credit:'2',selected:'10',capacity:'50',teaching_class_type:'FANKC',time_place:'1-16周 星期二 第1节-第2节'})
  assert.equal(fullCls.tone,0)
  const rOpen=solve([fullCls,openCls],{required:['OPT1'],onlyOpen:true})
  assert.equal(rOpen.top.length,1)
  assert.deepEqual(rOpen.top[0].groups[0],['41'])
})
test('calendar uses China local class times, escapes and folds UTF-8',()=>{
  const ics=calendar([{...a,name:'课,程;\\'+'测试'.repeat(25)},course('2','乙','9-17','日')],'2027-03-01')
  assert.equal(ics.match(/BEGIN:VEVENT/g).length,17)
  assert.ok(ics.includes('DTSTART:20270301T020000Z'))
  assert.ok(ics.includes('DTSTART:20270502T020000Z'))
  assert.ok(ics.includes('课\\,程\\;\\\\'))
  assert.ok(ics.split('\r\n').every(l=>Buffer.byteLength(l)<=75))
  assert.throws(()=>calendar([a],'2027-03-02'))
})
test('actual catalog and reference schedule',(t)=>{
  if(!fs.existsSync('courses_catalog.json')) return t.skip('courses_catalog.json not present on fresh clone')
  const all=Object.values(JSON.parse(fs.readFileSync('courses_catalog.json','utf8')).courses).map(prepare)
  assert.ok(all.length)
  assert.deepEqual(all.filter(c=>c.unknown).map(c=>c.id),[])
  const required=[...new Set(all.filter(c=>c.type==='方案内'&&!c.name.includes('机器人')).map(c=>c.key))]
  const result=solve(all,{required})
  assert.equal(result.top.length,3)
  for(const t of result.top){
    assert.deepEqual(issues(t.list),[])
    assert.ok(sum(t.list)<=22)
  }
  console.log({classes:all.length,combinations:result.complete,ms:result.ms})
})
test('custom bell times propagate to calendar and reject overlap',()=>{
  const custom=[...defaults]
  custom[2]='10:05-10:45'
  setPeriods(custom)
  assert.ok(calendar([a],'2027-03-01').includes('DTSTART:20270301T020500Z'))
  custom[2]='09:05-10:45'
  assert.throws(()=>setPeriods(custom))
  setPeriods(defaults)
})
