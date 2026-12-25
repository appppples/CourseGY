import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import {prepare,parseTime,solve,conflict,issues,sum,defaults,setPeriods} from './web/scheduler.js'
import {calendar} from './web/exporter.js'
import {layout} from './web/timetable.js'

const course=(id,key,weeks,day='一',examTime='')=>prepare({class_id:id,course_number:key,
  course_name:key,teacher:id,credit:'2',time_place:`${weeks}周 星期${day} 第3节-第4节 广州,`,examTime})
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
