const {chromium,webkit}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {createHmac}=require('node:crypto');
const assert=require('node:assert/strict');
const base=process.env.TEST_BASE_URL || 'http://127.0.0.1:8765';
const subject='Развитие компетенций руководителя проекта и проектных команд';
function auth(id){
    const f={auth_date:String(Math.floor(Date.now()/1000)),user:JSON.stringify({id})};
    const secret=createHmac('sha256','WebAppData').update('123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi').digest();
    f.hash=createHmac('sha256',secret).update(Object.keys(f).sort().map(k=>`${k}=${f[k]}`).join('\n')).digest('hex');
    return new URLSearchParams(f).toString();
}
(async()=>{
    async function action(id,data,status=200){
        const r=await fetch(base+'/api/action',{method:'POST',headers:{Authorization:'tma '+auth(id),'Content-Type':'application/json'},body:JSON.stringify(data)});
        assert.equal(r.status,status,await r.clone().text()); return r.json();
    }
    await action(900,{action:'create_lesson',date:'05.11.2026',time:'18:30-21:20',type:'ПЗ',subject,teacher:'Кучина О.В.',room:'СДО',group:''});
    const topics=[];
    for(const id of [101,102]){
        const r=await action(900,{action:'create_topic',title:'Выступление '+id,subject,deadline:'05.11.2026',isCommon:true});
        const topic=r.catalog.topics.find(t=>t.title==='Выступление '+id); topics.push(topic);
        await action(id,{action:'book_topic',topicId:topic.id});
    }
    const engine=process.env.TEST_ENGINE==='webkit'?webkit:chromium;
    const browser=await engine.launch({headless:true,...(engine===chromium?{channel:'msedge'}:{})});
    const errors=[];
    try{
        async function pageFor(id){
            const c=await browser.newContext({viewport:{width:390,height:844},timezoneId:'Europe/Moscow'});
            await c.addInitScript(raw=>{window.Telegram={WebApp:{initData:raw,ready(){},expand(){},BackButton:{show(){},onClick(){}}}};},auth(id));
            await c.route('**/telegram-web-app.js*',r=>r.fulfill({contentType:'application/javascript',body:'/* fixture */'}));
            const p=await c.newPage(); p.on('pageerror',e=>errors.push(e.message));
            await p.clock.install({time:new Date('2026-11-05T12:00:00+03:00')});
            await p.goto(base); await p.waitForFunction(()=>connected && document.getElementById('startupPanel').hidden);return p;
        }
        const a=await pageFor(101), b=await pageFor(102), observer=await pageFor(103);
        const queue=a.locator('.report-presentation-queue');
        assert.equal(await queue.count(),1); assert.equal(await queue.evaluate(e=>e.open),false);
        await queue.locator('summary').click();
        await queue.locator('.queue-slot.empty').nth(1).click();
        await a.waitForFunction(()=>!busy && presentationQueues[0].reports.some(r=>r.isMine && r.position===2));
        assert.equal(await queue.evaluate(e=>e.open),true);
        assert.equal(await queue.locator('.queue-slot.mine > b').textContent(),'2');
        await b.evaluate(()=>refreshState()); await b.locator('.report-presentation-queue summary').click();
        assert.equal(await b.locator('.queue-slot.occupied button').count(),0);
        await action(102,{action:'choose_presentation_position',date:'05.11.2026',subject,topicId:topics[1].id,position:2},409);
        await b.locator('.queue-slot.empty').click();
        await b.waitForFunction(()=>!busy && presentationQueues[0].reports.some(r=>r.isMine && r.position===1));
        await observer.locator('.report-presentation-queue summary').click();
        assert.equal(await observer.locator('.queue-topic-select').count(),0);
        await a.evaluate(()=>refreshState());
        assert.equal(await queue.evaluate(e=>e.open),true);
        assert.equal(await queue.locator('.queue-slot.occupied').count(),2);
        await queue.getByRole('button',{name:'Освободить',exact:true}).click();
        await a.waitForFunction(()=>!busy && !presentationQueues[0].reports.find(r=>r.isMine).position);
        await a.evaluate(()=>{presentationQueues[0].editable=false;renderToday();});
        assert.equal(await a.locator('.queue-slot.empty, .queue-topic-select, .queue-slot button').count(),0);
        assert.equal(await a.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
        assert.deepEqual(errors,[]);
        console.log('Passed: mobile queue, own-place selection/release, occupied protection, cross-user synchronization, collapsed list stays open, finished queue read-only.');
    }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
