const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const fs=require('node:fs')
const base=process.argv[2]||'http://127.0.0.1:8765/'
async function test(){
  const browser=await chromium.launch({channel:'msedge',headless:true})
  try{
    const page=await browser.newPage({viewport:{width:1440,height:900}})
    await page.addInitScript(()=>{
      const send=WebSocket.prototype.send
      window.capturedStops=0
      WebSocket.prototype.send=function(raw){
        const message=JSON.parse(raw)
        if(message.type==='snatch'){
          window.capturedSnatch=message
          window.activeWs=this
          if(!window.holdLiveForStopTest){
            this.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({type:'done',run_id:message.run_id,live:true,ms:0,success_count:0,failed_count:0})}))
          }
          return
        }
        if(message.type==='stop'&&window.holdLiveForStopTest){
          window.capturedStops++
          this.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({type:'stopped',run_id:message.run_id})}))
          return
        }
        return send.call(this,raw)
      }
    })
    page.setDefaultTimeout(4500)
    const errors=[]
    page.on('pageerror',e=>errors.push(e.message))
    page.on('console',msg=>{if(msg.type()==='error')errors.push(msg.text())})
    let state=null
    const mockAuth={
      connected:false,source:'none',cdp_port:9222,cdp_open:false,jnu_tab:false,
      tab_title:'',has_curl_file:false,student_code:'',student_name:'',campus:'',
      campus_name:'',college_name:'',token_preview:'',cookie_count:0,batches:[],
      server_offset_ms:0,rtt_ms:null,clock_synced:false,last_verified_at:'',error:'',
    }
    await page.route('**/*',async route=>{
      const req=route.request()
      const url=req.url()
      if(!url.startsWith(base)){errors.push(url);return route.abort()}
      if(url===base+'api/state'){
        if(req.method()==='PUT')state=req.postDataJSON()
        return route.fulfill({contentType:'application/json',body:JSON.stringify(state)})
      }
      // 拦截所有可能触发外网教务探测的端点，全程纯本地 Mock
      if(url===base+'api/auth/refresh'||url===base+'api/auth/status'){
        return route.fulfill({contentType:'application/json',body:JSON.stringify(mockAuth)})
      }
      if(url===base+'api/time/sync'){
        return route.fulfill({contentType:'application/json',body:JSON.stringify({
          ok:true,now:Date.now(),server_offset_ms:12,rtt_ms:18.5,clock_synced:true,server_time:'12:00:00.000',
        })})
      }
      if(url.startsWith(base+'api/cloud/')||url===base+'api/diagnostics'){
        return route.fulfill({contentType:'application/json',body:JSON.stringify({ok:true,live:false,capacities:{},checks:[],all_ok:true,checked_at:'12:00:00'})})
      }
      await route.continue()
    })
    const click=(action,id)=>page.locator(`[data-act="${action}"]${id==null?'':`[data-id="${id}"]`}`).first().click()
    const snap=async name=>{
      await page.mouse.move(1,1)
      await page.screenshot({path:`review-${name}.png`})
      const report=await page.evaluate(()=>({
        overflow:[...document.querySelectorAll('header,main,.center,.panel,.tabs,.planner,.result,.smart,.tiles,dialog[open],.row,.split,.groupName,.schedule')].filter(x=>x.scrollWidth>x.clientWidth+2).map(x=>x.className||x.tagName),
        icons:document.querySelectorAll('nav svg').length,
        lessons:document.querySelectorAll('.lesson').length
      }))
      console.log(name,report)
      if(report.overflow.length||report.icons!==4)errors.push(name+JSON.stringify(report))
    }
    await page.goto(base)
    console.log((await page.locator('body').innerText()).slice(0,200),errors)
    await page.waitForSelector('.lesson')
    const startChoice=page.locator('.groupTiming select').first()
    const startKey=(await startChoice.getAttribute('data-bind')).slice(6)
    await startChoice.selectOption('later')
    await page.waitForFunction(key=>document.querySelector(`.groupTiming select[data-bind="start:${CSS.escape(key)}"]`)?.value==='later',startKey)
    // 验证顶栏独立「校准教务时间」按钮可用
    await click('syncTime')
    await page.waitForFunction(()=>document.querySelector('#clock')?.textContent.includes('+0.01s'))
    await snap('planner')
    await page.locator('article:not(.inPlan):visible').first().hover()
    await page.waitForSelector('.ghost')
    await click('smart')
    await page.waitForSelector('.result')
    await snap('smart')
    assert.ok(await page.locator('.smart>section').evaluate(el=>el.scrollHeight<=el.clientHeight+1),'smart preferences overflow')
    await click('lock','12')
    await click('lock','12')
    await click('previewSmart','0')
    await click('returnSmart')
    await click('close')
    await click('command')
    assert.equal(await page.locator('[data-act="dry"],[data-act="rehearse"]').count(),0)
    assert.ok(!(await page.locator('.commandPage').innerText()).includes('Dry-Run'))
    await snap('command')
    await click('nav',2)
    // 动态挑选当前目录中的课程加入雷达，不硬编码班号
    for(let i=0;i<4;i++){
      await click('addWatch')
      const firstWatchBtn=page.locator('#watchList [data-act="radar"]').first()
      if(await firstWatchBtn.count()) await firstWatchBtn.click()
      else { await click('close'); break }
    }
    await click('watch')
    await snap('radar')
    await click('watch')
    await click('nav',3)
    assert.equal(await page.locator('.timingGrid input').count(),5)
    assert.equal(await page.locator('[data-bind=laterStartMode] option').count(),3)
    await page.locator('[data-bind=laterStartMode]').selectOption('together')
    assert.equal(await page.locator('.timingGrid input').count(),4)
    await page.locator('[data-bind=laterStartMode]').selectOption('after_priority')
    assert.equal(await page.locator('.timingGrid input').count(),4)
    await page.locator('[data-bind=laterStartMode]').selectOption('priority_or_delay')
    assert.equal(await page.locator('.timingGrid input').count(),5)
    assert.equal(await page.locator('[data-bind=windowSize],[data-bind=hedgeCount],[data-bind=strictVerify]').count(),0)
    await page.locator('[data-bind=requestIntervalMs]').fill('80')
    await page.locator('[data-bind=requestIntervalMs]').press('Tab')
    await page.waitForFunction(()=>document.querySelector('[data-bind=requestIntervalMs]')?.value==='80')
    await snap('settings')
    await click('periods')
    await click('savePeriods')
    await page.locator('[data-bind=monday]').fill('2027-03-01')
    const icsDownload=page.waitForEvent('download')
    await click('ics')
    const ics=await icsDownload
    assert.ok(fs.readFileSync(await ics.path(),'utf8').includes('BEGIN:VEVENT'))
    const dl=page.waitForEvent('download')
    await click('png')
    const file=await dl
    assert.ok(fs.statSync(await file.path()).size>10000)
    await click('set','theme:1')
    await click('set','density:1')
    await page.setViewportSize({width:1280,height:720})
    await snap('settings-compact')
    await click('nav',0)
    await snap('dark')
    await click('plans')
    await click('copy')
    await page.waitForFunction(()=>document.querySelector('select[data-bind=active]').options.length===2)
    await page.reload()
    await page.waitForSelector('.lesson')
    assert.equal(await page.locator('select[data-bind=active]').inputValue(),'1')
    assert.ok(state.plans[1].later.includes(startKey))
    assert.equal(state.requestIntervalMs,80)
    assert.ok(!Object.hasOwn(state,'windowSize'))
    assert.ok(!Object.hasOwn(state,'hedgeCount'))
    await click('cell','0-1')
    assert.ok(await page.locator('[data-act=clearCell]').isVisible())
    await click('clearCell')
    await click('tab',0)
    await page.locator('article .course').first().click()
    await page.locator('textarea').fill('本地备注示例')
    await click('star')
    await click('close')
    assert.equal(state.stars.length,1)
    assert.equal(Object.values(state.notes)[0],'本地备注示例')
    Object.assign(mockAuth,{connected:true,source:'cdp',student_name:'test',student_code:'test',token_preview:'***'})
    await click('command')
    await click('refreshCdp')
    await click('liveArm')
    await click('confirmLive')
    const sent=await page.evaluate(()=>window.capturedSnatch)
    assert.equal(sent.options.request_interval_ms,80)
    assert.equal(sent.options.timeout_sec,5)
    assert.equal(sent.options.pre_fire_sec,2)
    assert.equal(sent.options.stagger_ms,5)
    assert.equal(sent.options.later_start_mode,'priority_or_delay')
    assert.ok(sent.options.later_groups.length>0)
    assert.ok(sent.groups.flat().every(cid=>Object.hasOwn(sent.options.begin_times,cid)))
    assert.ok(!Object.hasOwn(sent.options,'window_size'))
    assert.ok(!Object.hasOwn(sent.options,'hedge_count'))
    // Verify streaming step updates keep the stop button DOM node intact so one click always works.
    await page.evaluate(()=>{window.holdLiveForStopTest=true;window.capturedStops=0})
    await click('liveArm')
    await click('confirmLive')
    await page.waitForSelector('[data-act="stop"]')
    const sameStopBtn=await page.evaluate(()=>{
      const btn=document.querySelector('.countdown [data-act="stop"]')
      const cid=window.capturedSnatch.groups[0][0]
      for(let i=1;i<=10;i++){
        window.activeWs.dispatchEvent(new MessageEvent('message',{data:JSON.stringify({
          type:'step',group:cid,cid,rank:1,phase:'持续重试中',detail:'繁忙',ms:20,attempts:i,live:true,overload_count:i,rate_limit_count:0,
        })}))
      }
      return btn===document.querySelector('.countdown [data-act="stop"]')
        && document.querySelector('#cmdRows')?.textContent.includes('持续重试中')
        && document.querySelector('#cmdCounters')?.textContent.includes('10 次')
    })
    assert.equal(sameStopBtn,true,'streaming step updates must not recreate the stop button')
    await page.locator('.countdown .split > button[data-act="stop"]').click()
    await page.waitForFunction(()=>window.capturedStops===1)
    assert.deepEqual(errors,[])
  }finally{await browser.close()}
}
test().catch(e=>{console.error(e);process.exitCode=1})
