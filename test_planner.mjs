import test from 'node:test'
import assert from 'node:assert/strict'
import {prepare} from './web/scheduler.js'
import {library,queue,sortOptions} from './web/views.js'

const course=(id,key,day='一')=>prepare({
  class_id:id,course_number:key,course_name:key,teacher:'教师'+id,credit:'2',
  capacity:'40',selected:'10',teaching_class_type:'FANKC',
  time_place:`1-16周 星期${day} 第3节-第4节`,
})
const all=[course('1','A'),course('2','A','二'),course('3','B','三'),course('4','C','四'),course('5','D')]
const by=Object.fromEntries(all.map(c=>[c.id,c]))
const state=()=>({fixed:[],stars:[],banned:[],notes:{},wishes:{}})
const ui=()=>({q:'',tab:0,safe:false,open:false,star:false,cell:'',sort:'default',
  grouped:true,bundleToggle:new Map(),expandAll:null,expanded:new Set()})
const context=(plan={groups:[],later:[]})=>({s:state(),all,by,plan,ui:ui(),list:plan.groups.map(g=>by[g[0]]).filter(Boolean)})
const ids=html=>[...html.matchAll(/<article[^>]+data-hover="([^"]+)"/g)].map(m=>m[1])
const keys=html=>[...html.matchAll(/data-bundle="([^"]+)"/g)].map(m=>m[1])

test('queue separates timing groups and keeps indices for within-section moves',()=>{
  const ctx=context({groups:[['3'],['1','2'],['4'],['5']],later:['B','C']})
  const html=queue(ctx)
  const [priority,later]=html.split('data-queue-section="later"')
  assert.match(priority,/data-queue-section="priority"/)
  assert.match(priority,/id="queue-priority"[\s\S]*?优先抢/)
  assert.match(later,/id="queue-later"[\s\S]*?随后选/)
  assert.deepEqual([...priority.matchAll(/data-key="([^"]+)"/g)].map(m=>m[1]),['A','D'])
  assert.deepEqual([...later.matchAll(/data-key="([^"]+)"/g)].map(m=>m[1]),['B','C'])
  assert.match(priority,/data-act="moveDown" data-id="1:3"/)
  assert.match(priority,/data-act="moveUp" data-id="3:1"/)
  for(const section of [priority,later]) {
    assert.match(section,/>2 门</)
    assert.deepEqual([...section.matchAll(/class="number">(\d+)/g)].map(m=>m[1]),['01','02'])
  }
  assert.match(priority,/P2 · 教师2/)
})

test('both timing sections stay visible when empty or when a group contains missing ids',()=>{
  for(const plan of [{groups:[],later:[]},{groups:[['missing'],['1']],later:['A']}]) {
    const html=queue(context(plan))
    assert.equal((html.match(/data-queue-section=/g)||[]).length,2)
    assert.match(html,/class="queueEmpty"/)
    assert.match(html,/class="queueCount">0 门/)
    assert.ok(!html.includes('data-key="undefined"'))
  }
})

test('choosing and replacing primaries or backups preserves catalog order for every sort',()=>{
  for(const grouped of [true,false])for(const [sort] of sortOptions) {
    const ctx=context()
    Object.assign(ctx.ui,{grouped,sort})
    const before=library(ctx).rows
    for(const groups of [[['4']],[['2','1'],['4']],[['1','2'],['4']]]) {
      ctx.plan.groups=groups
      ctx.list=groups.map(g=>by[g[0]])
      ctx.s.fixed=['3']
      const after=library(ctx).rows
      assert.deepEqual(ids(after),ids(before),`${sort}, grouped=${grouped}`)
      assert.deepEqual(keys(after),keys(before),`${sort}, grouped=${grouped}`)
    }
  }
})

test('conflict filtering retains same-course alternatives while excluding other conflicts',()=>{
  const ctx=context({groups:[['1']],later:[]})
  ctx.ui.safe=true
  const result=library(ctx)
  assert.deepEqual(ids(result.rows),['1','2','3','4'])
  assert.equal(result.courseCount,3)
  ctx.ui.cell='0-3'
  assert.deepEqual(ids(library(ctx).rows),['1'])
  ctx.ui.cell=''
  ctx.list.push(by['3'])
  assert.ok(ids(library(ctx).rows).includes('2'))
})
