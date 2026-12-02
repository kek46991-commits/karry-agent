const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {JSDOM}=require('jsdom');
const html=fs.readFileSync('static/admin.html','utf8');
const tick=(ms=10)=>new Promise(r=>setTimeout(r,ms));
const json=(body,status=200)=>({ok:status<400,status,json:async()=>body});

function setup({saved,google={configured:true,connected:false}}={}){
  const calls=[],opened=[];
  const dom=new JSDOM(html,{url:'https://example.onrender.com/admin',runScripts:'dangerously',beforeParse(window){
    if(saved)window.sessionStorage.setItem('karry-admin-token',saved);
    window.open=url=>{opened.push(url);return {closed:false};};
    window.fetch=async(url,request={})=>{
      const auth=request.headers?.Authorization;calls.push({url,auth});
      if(auth!=='Bearer good-token')return json({detail:'unauthorized'},401);
      if(url==='/api/admin/me')return json({admin:true});
      if(url==='/api/google/status')return json({...google,email:google.connected?'owner@example.com':'',scopes:[]});
      if(url==='/api/google/oauth/start')return json({authorize_url:'https://accounts.google.com/o/oauth2/v2/auth?x=1'});
      if(url==='/api/google/disconnect'){google.connected=false;return json({disconnected:true});}
      return json({},404);
    };
  }});
  return {dom,win:dom.window,$:id=>dom.window.document.getElementById(id),calls,opened,google};
}

test('admin page has no shop, product or legal-review sections',()=>{
  const s=setup();
  assert.doesNotMatch(s.win.document.body.textContent,/商品|ショップ|注文|審査|1688|ラクマート|下書き/);
  assert.equal(s.win.document.querySelectorAll('input[type=file]').length,0);
  s.win.close();
});

test('dashboard stays hidden until the admin token is verified',async()=>{
  const s=setup();const {$}=s;
  assert.equal($('dashboard').hidden,true);assert.equal($('login').hidden,false);
  $('adminToken').value='wrong';$('loginForm').dispatchEvent(new s.win.Event('submit',{cancelable:true}));await tick();
  assert.equal($('dashboard').hidden,true);assert.match($('loginStatus').textContent,/ログイン/);
  assert.equal(s.calls.filter(c=>c.url!=='/api/admin/me').length,0);
  $('adminToken').value='Bearer good-token';$('loginForm').dispatchEvent(new s.win.Event('submit',{cancelable:true}));await tick(30);
  assert.equal($('dashboard').hidden,false);assert.equal($('adminToken').value,'');
  assert.equal(s.win.sessionStorage.getItem('karry-admin-token'),'good-token');
  assert.ok(s.calls.some(c=>c.url==='/api/google/status'));
  $('logout').click();assert.equal($('dashboard').hidden,true);assert.equal(s.win.sessionStorage.getItem('karry-admin-token'),null);
  s.win.close();
});

test('Google account-link section: status, one-click connect opens consent, disconnect',async()=>{
  const s=setup({saved:'good-token'});const {$}=s;
  await tick(40);
  assert.equal($('googleLink').hidden,false);assert.match($('googleStatus').textContent,/未連携/);assert.equal($('googleDisconnect').hidden,true);
  $('googleConnect').click();await tick(20);
  assert.deepEqual(s.opened,['https://accounts.google.com/o/oauth2/v2/auth?x=1']);
  s.google.connected=true;
  s.win.dispatchEvent(new s.win.MessageEvent('message',{data:{type:'google-oauth',ok:true}}));await tick(20);
  assert.match($('googleStatus').textContent,/連携済み：owner@example.com/);assert.equal($('googleDisconnect').hidden,false);
  $('googleDisconnect').click();await tick(20);
  assert.match($('googleStatus').textContent,/未連携/);
  s.win.close();
});
