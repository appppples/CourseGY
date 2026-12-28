const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const http=require('node:http')
const fs=require('node:fs/promises')
const path=require('node:path')

async function test(){
  const courses={}
  for(let i=1;i<=16;i++)for(let j=1;j<=2;j++){
    const id=String(i*10+j),key='C'+String(i).padStart(2,'0')
    const start=Math.floor((i-1)/5)*2+1
    courses[id]={class_id:id,course_number:key,course_name:'课程'+String(i).padStart(2,'0'),
      teacher:'教师'+j,credit:'1',capacity:'60',selected:'10',teaching_class_type:'FANKC',
      time_place:`1-16周 星期${'一二三四五'[(i-1)%5]} 第${start}节-第${start+1}节`,
      batch_code:'test',batch_type:'02'}
  }
  courses.general={class_id:'general',course_number:'GEN',course_name:'通选测试课',
    teacher:'通选教师',credit:'2',capacity:'80',selected:'8',nature:'选修',
    teaching_class_type:'XGXK',time_place:'1-16周 星期一 第3节-第4节',
    batch_code:'general-batch',batch_type:'01'}
  courses.other={class_id:'other',course_number:'OTH',course_name:'其他性质课',
    teacher:'其他教师',credit:'1',capacity:'50',selected:'2',nature:'通识教育',
    teaching_class_type:'XGXK',time_place:'1-16周 星期二 第3节-第4节',
    batch_code:'general-batch',batch_type:'01'}
  const catalog={courses,reference:[],batches:[
    {code:'test',name:'专业课测试批次',type_code:'02'},
    {code:'general-batch',name:'通选测试批次',type_code:'01'},
  ],browsers:[]}
  let state={version:2,active:0,sound:false,sessionGuard:false,
    plans:[{name:'测试方案',groups:[['11','12'],['21'],['31'],['41'],['51'],['61']],later:['C02','C04','C06']}]}
  const errors=[]
  const server=http.createServer(async(req,res)=>{
    try{
      const url=new URL(req.url,'http://localhost')
      let body
      if(url.pathname==='/api/state'){
        if(req.method==='PUT'){
          let raw=''
          for await(const chunk of req)raw+=chunk
          state=JSON.parse(raw)
        }
        body=state
      }else if(url.pathname==='/api/catalog')body=catalog
      else if(url.pathname==='/api/clock')body={now:Date.now(),clock_synced:false}
      else if(url.pathname==='/api/auth/credentials')body={configured:false,username:''}
      else if(['/api/auth/status','/api/auth/refresh'].includes(url.pathname))body={connected:false,source:'none'}
      else if(url.pathname.startsWith('/api/'))throw Error('Unexpected API '+url.pathname)
      if(body!==undefined){
        res.writeHead(200,{'Content-Type':'application/json'})
        return res.end(JSON.stringify(body))
      }
      const name=url.pathname==='/'?'index.html':url.pathname.slice(1)
      if(!/^[a-z.-]+$/.test(name))throw Error('Unexpected asset '+name)
      const asset=await fs.readFile(path.join(__dirname,'web',name))
      res.writeHead(200,{'Content-Type':name.endsWith('.js')?'text/javascript':name.endsWith('.css')?'text/css':'text/html'})
      res.end(asset)
    }catch(error){
      errors.push(error.message)
      res.writeHead(500)
      res.end(error.message)
    }
  })
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve))
  let browser
  try{
    browser=await chromium.launch(process.argv[2]
      ?{executablePath:process.argv[2],headless:true}
      :{channel:'msedge',headless:true})
    const page=await browser.newPage({viewport:{width:1440,height:900},reducedMotion:'reduce'})
    page.setDefaultTimeout(5000)
    page.on('pageerror',error=>errors.push(error.message))
    await page.addInitScript(()=>{
      window.WebSocket=class extends EventTarget{
        constructor(){
          super()
          this.readyState=1
          setTimeout(()=>this.onopen?.(),0)
        }
        send(){throw Error('Unexpected WebSocket submission')}
      }
    })
    const base=`http://127.0.0.1:${server.address().port}/`
    await page.route('**/*',route=>route.request().url().startsWith(base)?route.continue():route.abort())
    const saveWith=action=>Promise.all([
      page.waitForResponse(r=>r.url()===base+'api/state'&&r.request().method()==='PUT'),
      action(),
    ])
    const clickSave=locator=>saveWith(()=>locator.click())
    const bundle=key=>page.locator(`#library [data-bundle="${key}"]`)
    const row=id=>page.locator(`#library article[data-hover="${id}"]`)
    const order=()=>page.locator('#library article').evaluateAll(els=>els.map(el=>el.dataset.hover))
    const section=mode=>page.locator(`[data-queue-section="${mode}"]`)
    const queueKeys=mode=>section(mode).locator('[data-key]').evaluateAll(els=>els.map(el=>el.dataset.key))
    const position=id=>row(id).evaluate(el=>({
      top:el.getBoundingClientRect().top,
      scroll:document.querySelector('#library').scrollTop,
    }))
    const unchanged=async(id,before)=>{
      const after=await position(id)
      assert.ok(Math.abs(after.top-before.top)<1,`row moved ${JSON.stringify({before,after})}`)
      assert.ok(Math.abs(after.scroll-before.scroll)<1,'library scroll changed')
    }
    await page.goto(base)
    await page.waitForSelector('.queueSection')
    assert.equal(await row('general').count(),0,'general batch course is outside the selected professional batch')
    await page.locator('header select[data-bind=batch]').selectOption('general-batch')
    assert.equal(await row('general').count(),1,'selected general batch course is visible')
    assert.equal(await row('11').count(),0,'professional course is outside the selected general batch')
    assert.match(await page.locator('#library').innerText(),/选修/)
    await page.locator('.natureFilter button[data-id=其他]').click()
    assert.equal(await row('general').count(),0,'nature filter hides elective courses')
    assert.equal(await row('other').count(),1,'other nature filter keeps non-required non-elective courses')
    await page.locator('.natureFilter button[data-id=all]').click()
    await page.locator('header select[data-bind=batch]').selectOption('test')
    assert.equal(await row('11').count(),1,'switching back restores professional courses')
    assert.deepEqual(await queueKeys('priority'),['C01','C03','C05'])
    assert.deepEqual(await queueKeys('later'),['C02','C04','C06'])
    await bundle('C11').locator('.bundleHead').click()
    await bundle('C12').locator('.bundleHead').click()
    await row('121').scrollIntoViewIfNeeded()
    const beforeOrder=await order(),before=await position('121')
    await clickSave(row('121').locator('[data-act=first]'))
    await unchanged('121',before)
    assert.deepEqual(await order(),beforeOrder)
    assert.ok(await bundle('C11').evaluate(el=>el.classList.contains('open')))
    assert.ok(await bundle('C12').evaluate(el=>el.classList.contains('open')))
    await row('122').scrollIntoViewIfNeeded()
    const backupPosition=await position('122')
    await clickSave(row('122').locator('[data-act=backup]'))
    await unchanged('122',backupPosition)
    assert.deepEqual(state.plans[0].groups.at(-1),['121','122'])
    await clickSave(row('122').locator('[data-act=first]'))
    await unchanged('122',backupPosition)
    assert.deepEqual(state.plans[0].groups.at(-1),['122','121'])
    assert.deepEqual(await order(),beforeOrder)
    await page.locator('[data-bind=safe]').check()
    assert.equal(await row('121').count(),1)
    assert.equal(await row('122').count(),1)
    await row('122').scrollIntoViewIfNeeded()
    await clickSave(row('122').locator('[data-act=first]'))
    assert.equal(await row('122').count(),1)
    await clickSave(row('122').locator('[data-act=backup]'))
    assert.deepEqual(state.plans[0].groups.at(-1),['121','122'])
    await page.locator('[data-act=toggleGroup]').click()
    await row('121').scrollIntoViewIfNeeded()
    const flatOrder=await order(),flatPosition=await position('121')
    await clickSave(row('121').locator('[data-act=first]'))
    await unchanged('121',flatPosition)
    assert.deepEqual(await order(),flatOrder)
    await page.locator('[data-act=toggleGroup]').click()

    const laterBefore=await queueKeys('later')
    await clickSave(page.locator('[data-key=C03] [data-act=moveUp]'))
    assert.deepEqual(await queueKeys('priority'),['C03','C01','C05','C12'])
    assert.deepEqual(await queueKeys('later'),laterBefore)
    await clickSave(page.locator('[data-key=C03] [data-act=moveDown]'))
    await saveWith(()=>page.locator('[data-bind="start:C12"]').selectOption('later'))
    assert.deepEqual(await queueKeys('later'),['C02','C04','C06','C12'])
    await page.reload()
    await page.waitForSelector('[data-key=C12]')
    assert.deepEqual(await queueKeys('later'),['C02','C04','C06','C12'])
    for(const [width,height,theme] of [[1440,900,0],[1280,720,1]]){
      await page.setViewportSize({width,height})
      await page.locator('[data-act=nav][data-id="3"]').click()
      await clickSave(page.locator(`[data-act=set][data-id="theme:${theme}"]`))
      await page.locator('[data-act=nav][data-id="0"]').click()
      const overlaps=await page.locator('.queueSectionHead').evaluateAll(heads=>heads.some(el=>{
        const title=el.querySelector('h3').getBoundingClientRect(),count=el.querySelector('.queueCount').getBoundingClientRect()
        return title.right>count.left||count.right>el.getBoundingClientRect().right
      }))
      assert.equal(overlaps,false,'queue headings overlap')
      await page.screenshot({path:`review-planner-groups-${width}.png`})
    }

    state.plans[0]={name:'拖动测试',groups:[['11','12'],['21']],later:['C02']}
    await page.reload()
    await page.waitForSelector('.group[data-key=C02]')
    await saveWith(()=>page.locator('.group[data-key=C02]').dragTo(section('priority').locator('.queueSectionHead')))
    assert.deepEqual(await queueKeys('later'),[])
    assert.equal(await section('later').locator('.queueEmpty').count(),1)
    await saveWith(()=>page.locator('.group[data-key=C01]').dragTo(section('later').locator('.queueEmpty')))
    assert.deepEqual(await queueKeys('later'),['C01'])
    assert.deepEqual(await queueKeys('priority'),['C02'])
    await page.locator('[data-act=expand][data-id=C01]').click()
    await saveWith(()=>page.locator('[data-key=C01] [data-rank="1"]').dragTo(page.locator('[data-key=C01] [data-rank="0"]')))
    assert.deepEqual(state.plans[0].groups.find(g=>g.includes('11')),['12','11'])

    state.plans[0]={name:'添加与删除',groups:[],later:[]}
    state.fixed=[]
    await page.reload()
    await page.waitForSelector('.addDestination')
    await page.locator('.addDestination select').selectOption('later')
    await bundle('C07').locator('.bundleHead').click()
    await clickSave(row('71').locator('[data-act=first]'))
    assert.deepEqual(state.plans[0].later,['C07'])
    assert.deepEqual(await queueKeys('later'),['C07'])
    await page.locator('.addDestination select').selectOption('priority')
    await clickSave(row('72').locator('[data-act=backup]'))
    assert.deepEqual(state.plans[0].groups,[['71','72']])
    assert.deepEqual(state.plans[0].later,['C07'],'backups inherit their course group')
    await page.locator('#grid .lesson[data-id="71"]').first().click()
    assert.equal(await page.locator('dialog [data-act=removeCourse]').count(),1)
    await saveWith(()=>page.locator('dialog [data-bind="start:C07"]').selectOption('priority'))
    assert.deepEqual(state.plans[0].later,[])
    await page.screenshot({path:'review-course-detail.png'})
    await clickSave(page.locator('dialog [data-act=removeCourse]'))
    assert.deepEqual(state.plans[0].groups,[])
    assert.equal(await page.locator('#grid .lesson[data-id="71"]').count(),0)
    await bundle('C08').locator('.bundleHead').click()
    await row('81').locator('[data-act=detail]').click()
    await page.locator('dialog [data-bind=addTo]').selectOption('later')
    await clickSave(page.locator('dialog [data-act=first]'))
    assert.deepEqual(await queueKeys('later'),['C08'])
    assert.deepEqual(state.plans[0].later,['C08'])
    await section('later').locator('.groupTiming select').click()
    await page.screenshot({path:'review-course-menu.png'})
    await page.keyboard.press('Escape')
    await clickSave(section('later').locator('[data-act=removeCourse]'))
    assert.deepEqual(state.plans[0].groups,[])
    assert.deepEqual(state.plans[0].later,[])
    state.fixed=['91']
    await page.reload()
    await page.waitForSelector('#grid .lesson[data-id="91"]')
    await page.locator('#grid .lesson[data-id="91"]').first().click()
    assert.equal(await page.locator('dialog [data-act=removeCourse]').count(),0)
    assert.equal(await page.locator('dialog [data-act=first]').count(),0)
    await page.locator('dialog [data-act=close]').click()
    for(const [width,height,theme] of [[1440,900,0],[1280,720,1]]){
      await page.setViewportSize({width,height})
      await page.locator('[data-act=nav][data-id="3"]').click()
      await clickSave(page.locator(`[data-act=set][data-id="theme:${theme}"]`))
      const sections=await page.locator('.settingsSection').evaluateAll(els=>els.map(el=>{
        const r=el.getBoundingClientRect()
        return {left:r.left,right:r.right,top:r.top,bottom:r.bottom}
      }))
      assert.equal(sections.length,4)
      for(let i=1;i<sections.length;i++){
        assert.equal(sections[i].left,sections[0].left)
        assert.ok(sections[i].top>=sections[i-1].bottom)
      }
      await page.locator('[data-bind=laterStartMode]').selectOption('after_priority')
      assert.equal(await page.locator('[data-bind=laterDelaySec]').count(),0)
      await page.locator('[data-bind=laterStartMode]').selectOption('priority_or_delay')
      assert.equal(await page.locator('[data-bind=laterDelaySec]').count(),1)
      await page.locator('[data-bind=laterDelaySec]').fill('4')
      await page.locator('[data-bind=laterDelaySec]').press('Tab')
      await page.locator('[data-bind=useSavedLoginCredentials]').check()
      assert.equal(await page.locator('#loginUsername').count(),1)
      await page.locator('[data-bind=useSavedLoginCredentials]').uncheck()
      assert.equal(await page.locator('#loginUsername').count(),0)
      const overflow=await page.locator('.settingsList,.settingsSection,.timingGrid,.timingGrid label').evaluateAll(els=>
        els.filter(el=>el.scrollWidth>el.clientWidth+2).map(el=>el.className))
      assert.deepEqual(overflow,[])
      await page.locator('[data-bind=laterStartMode]').scrollIntoViewIfNeeded()
      await page.screenshot({path:`review-settings-flow-${width}.png`})
    }
    assert.deepEqual(errors,[])
    console.log('Planner UI passed: stable selection, backups, groups, deletion, fixed-course protection, settings flow, light/dark layouts')
  }finally{
    if(browser)await browser.close()
    await new Promise(resolve=>server.close(resolve))
  }
}
test().catch(error=>{console.error(error);process.exitCode=1})
