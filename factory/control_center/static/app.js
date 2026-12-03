
'use strict';
const uiReadOnly=new URLSearchParams(location.search).get('readonly')==='1';
const uiPreview=new URLSearchParams(location.search).get('preview')==='1';
class DCLogic {
 constructor(){this.state={};}
 setState(patch){const changedScope=patch.scope&&patch.scope!==this.state.scope;Object.assign(this.state,patch);if(changedScope&&!uiPreview){L.graph=null;render();refreshLive();}else{render();if(!uiPreview&&(patch.tab==='log'||patch.view==='log'))refreshLive();}}
}
function value(path,scope){return path.trim().split('.').reduce((v,k)=>v==null?undefined:v[k],scope);}
function fill(text,scope){return text.replace(/\{\{\s*([^}]+)\s*\}\}/g,(_,p)=>String(value(p,scope)??''));}
function cloneBound(node,scope){
 if(node.nodeType===3){return document.createTextNode(fill(node.textContent,scope));}
 if(node.nodeType!==1)return node.cloneNode(false);
 if(node.tagName==='SC-IF'){
  const out=document.createDocumentFragment(),expr=node.getAttribute('value').replace(/[{}]/g,'').trim();
  if(value(expr,scope))for(const child of node.childNodes)out.append(cloneBound(child,scope));
  return out;
 }
 if(node.tagName==='SC-FOR'){
  const out=document.createDocumentFragment(),expr=node.getAttribute('list').replace(/[{}]/g,'').trim();
  for(const item of value(expr,scope)||[])for(const child of node.childNodes)out.append(cloneBound(child,{...scope,[node.getAttribute('as')]:item}));
  return out;
 }
 const out=node.cloneNode(false);
 for(const attr of [...out.attributes]){
  if(attr.name.startsWith('on')){
   out.removeAttribute(attr.name);
   const fn=value(attr.value.replace(/[{}]/g,'').trim(),scope);
   if(typeof fn==='function')out.addEventListener(attr.name.slice(2).toLowerCase(),fn);
  }else if(attr.value.includes('{{'))out.setAttribute(attr.name,fill(attr.value,scope));
  if(attr.name.startsWith('hint-'))out.removeAttribute(attr.name);
 }
 for(const child of node.childNodes)out.append(cloneBound(child,scope));
 return out;
}
let component,afterRender=()=>{};
function render(){
 if(!uiPreview){renderLive();return;}
 const draft=document.getElementById('msg')?.value||'',focus=document.activeElement?.id,sy=scrollY;
 const frag=document.createDocumentFragment(),scope=component.renderVals();
 const template=document.getElementById(new URLSearchParams(location.search).has('kit')?'kit-template':'factory-template');
 for(const child of template.content.childNodes)frag.append(cloneBound(child,scope));
 const root=document.getElementById('factory-root');root.replaceChildren(frag);
 const field=document.getElementById('msg');if(field)field.value=draft;
 root.querySelectorAll('a[href="Main.dc.html"]').forEach(a=>a.href='app.html'+(uiPreview?'?preview=1':''));
 root.querySelectorAll('a[href="Brain.dc.html"]').forEach(a=>a.href='brain.html'+(uiPreview?'?preview=1':''));
 afterRender(root,scope);
 if(focus)document.getElementById(focus)?.focus({preventScroll:true});
 scrollTo(0,sy);
}


class Component extends DCLogic {
constructor(props) {
super(props);
this.state = { tab: 'team', open: 'w1', picker: null, filter: 'all', council: false, mode: 'auto', chosen: {}, director: 'Claude Opus', dirOpen: false, wide: false };
}
renderVals() {
const s = this.state;
const set = (o) => this.setState(o);
const C = { done: '#3BEA8C', live: '#FFA838', wait: '#8FA6C0', warn: '#FF5C6B', you: '#2FE3EE' };
const bar = (pct, col) => 'width:' + pct + '%;height:100%;border-radius:3px;background:' + col;
const limCol = (p) => p < 20 ? '#FF5C6B' : p < 45 ? '#FFA838' : '#3BEA8C';

const chainDefs = [
['Директор', 'Д', s.director, 'ведёт', 'live'],
['Архитектор', 'А', 'GPT-5', 'готово', 'done'],
['Дизайнер', 'Ди', 'Gemini 2.5 Pro', 'работает', 'live'],
['Разработчики ×4', 'Р', 'Codex · Qwen3', 'работают', 'live'],
['Ревьюер', 'Рв', 'Claude Sonnet', 'нашёл ошибку', 'warn'],
['Тестировщик', 'Т', 'GPT-5 mini', 'ждёт', 'wait'],
['Монтажёр', 'М', 'Kimi', 'черновик готов', 'done'],
['Приёмщик', 'П', 'Владелец', 'ждёт тебя', 'you']
];
const chain = chainDefs.map(([role, short, model, status, k]) => {
const col = C[k];
const glow = k === 'live' || k === 'warn';
return {
role, short, model, status,
box: 'flex:0 0 auto;min-width:100px;display:flex;flex-direction:column;align-items:center;gap:3px;padding:9px 8px;border-radius:10px;background:#0D1C35;border:1px solid ' + col + (glow ? ';box-shadow:0 0 14px ' + col + '55' : '') + (k === 'wait' ? ';opacity:.7' : ''),
badge: 'width:30px;height:30px;border-radius:15px;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;background:' + col + '22;color:' + col + ';border:1px solid ' + col,
statusStyle: 'font-size:11px;font-weight:600;color:' + col
};
});

const tabDefs = [['map','Процесс'],['team','Команда'],['judges','Судьи'],['graph','Граф знаний'],['log','Протокол'],['memory','Память']];
const tabs = tabDefs.map(([id, label]) => ({
label,
pick: () => set({ tab: id, picker: null }),
style: s.tab === id
? 'height:44px;padding:0 10px;border:none;border-bottom:2px solid #2FE3EE;background:transparent;font-size:12px;font-weight:600;color:#8AF4F9'
: 'height:44px;padding:0 10px;border:none;border-bottom:2px solid transparent;background:transparent;font-size:12px;color:#8FA6C0'
}));

const providerDefs = [
['Claude · подписка', '5-часовое окно', 62, 'осталось ~62% · сброс в 20:10', 'оценка'],
['ChatGPT · подписка', 'недельный лимит Codex', 40, 'осталось ~40% · сброс в пн', 'оценка'],
['Kimi · подписка', 'дневной лимит', 75, 'осталось ~75%', 'оценка'],
['OpenRouter · баланс', 'платные модели', 68, '$6.80 из $10 на балансе', 'точно'],
['OpenRouter · бесплатные', 'запросы в день', 24, '12 из 50 запросов осталось', 'точно']
];
const providers = providerDefs.map(([name, what, pct, left, kind]) => ({
name, what, left, kind,
bar: bar(pct, limCol(pct)),
kindStyle: 'font-size:10px;font-weight:600;color:' + (kind === 'точно' ? '#3BEA8C' : '#FFA838')
}));

const stepDefs = [
{ id:'s1', title:'Архитектура и ТЗ', k:'done', status:'готово', stream:'Общий', agent:'Архитектор', model:'GPT-5', via:'подписка ChatGPT', by:'директор: «сложная декомпозиция»', input:'задача + ответ про ESP32', out:'architecture.pdf', cost:'$0.00', nowLabel:'Итог', log:['4 потока, 16 шагов, зависимости записаны'] },
{ id:'w1', title:'Замена сервопривода', k:'live', status:'работает', stream:'Железо', agent:'Механик-2', model:'DeepSeek V3', via:'OpenRouter', by:'директор: «расчёт, средняя сложность»', input:'замечание ревьюера + BOM.csv', out:'servo-calc.md', cost:'$0.03 пока', nowLabel:'Прямо сейчас · 18:04:12', log:['18:03 прочитал замечание ревьюера','18:03 сравнивает MG996R и DS3218','18:04 считает момент при плече 6 см…'] },
{ id:'w2', title:'Пересчёт питания', k:'live', status:'работает', stream:'Железо', agent:'Электронщик', model:'Qwen3 Coder', via:'OpenRouter · бесплатно', by:'директор: «простой расчёт»', input:'wiring v1', out:'power.md', cost:'$0.00', nowLabel:'Прямо сейчас · 18:04:10', log:['18:04 пиковый ток двух приводов…'] },
{ id:'s3', title:'Прошивка слежения', k:'warn', status:'спор', stream:'Прошивка', agent:'Разработчик-1', model:'GPT-5 Codex', via:'подписка ChatGPT', by:'ты закрепил', input:'architecture.pdf', out:'tracking.c + тесты', cost:'$0.00', nowLabel:'Спор', log:['ревьюер: «нет теста на потерю объекта»','разработчик: тест есть, test_lost_target','судьи обсуждают'] },
{ id:'w3', title:'Экраны приложения', k:'live', status:'работает', stream:'Приложение', agent:'Дизайнер', model:'Gemini 2.5 Pro', via:'OpenRouter', by:'директор нашёл на OpenRouter', input:'architecture.pdf + решение Flutter', out:'screens.fig', cost:'$0.08 пока', nowLabel:'Прямо сейчас · 18:04:05', log:['18:03 экран «Слежение» готов','18:04 рисует «Настройки камеры»…'] },
{ id:'w4', title:'Код приложения', k:'live', status:'работает', stream:'Приложение', agent:'Разработчики 2 и 3', model:'Codex · Qwen3 Coder', via:'подписка + бесплатно', by:'директор', input:'architecture.pdf + экраны', out:'app/ (Flutter)', cost:'$0.02 пока', nowLabel:'Прямо сейчас', log:['Разработчик-2: BLE-подключение к ESP32','Разработчик-3: экран слежения по макету'] },
{ id:'s5', title:'Черновик ролика', k:'done', status:'ждёт одобрения', stream:'Ролик', agent:'Монтажёр', model:'Kimi', via:'подписка Kimi', by:'директор', input:'script.md + экраны', out:'promo-v1.mp4', cost:'$0.00', nowLabel:'Итог', log:['30 сек, 8 сцен, без озвучки'] },
{ id:'s4', title:'Тесты и приёмка', k:'wait', status:'ждёт', stream:'Общий', agent:'Тестировщик → Приёмщик', model:'GPT-5 mini → Владелец', via:'—', by:'директор', input:'после всех потоков', out:'test-report.md', cost:'—', nowLabel:'Ожидание', log:['начнётся, когда закончат потоки'] }
];
const steps = stepDefs.map((d) => {
const isOpen = s.open === d.id;
return Object.assign({}, d, {
isOpen,
arrow: isOpen ? '▾' : '▸',
statusStyle: 'font-size:12px;white-space:nowrap;color:' + C[d.k],
box: 'border-radius:10px;background:#0D1C35;border:1px solid ' + (d.k === 'live' ? 'rgba(255,168,56,.55)' : d.k === 'warn' ? 'rgba(255,92,107,.55)' : '#1B3358'),
toggle: () => set({ open: isOpen ? null : d.id })
});
});

const agentDefs = [
{ id:'a1', name:'Директор', stream:'всё задание', model:s.director, by:'выбрал ты', live:true, task:'ведёт 4 потока, ждёт привод', tp:56, ctxU:84, ctxM:200, tok:'312K вх / 18K вых', lim:62, limLabel:'Claude: окно 5 ч' },
{ id:'a3', name:'Дизайнер', stream:'приложение', model:'Gemini 2.5 Pro', by:'директор нашёл на OpenRouter', live:true, task:'экран «Настройки камеры»', tp:70, ctxU:120, ctxM:1000, tok:'96K вх / 22K вых', lim:68, limLabel:'OpenRouter: баланс' },
{ id:'a5', name:'Разработчик-2', stream:'приложение', model:'GPT-5 Codex', by:'директор', live:true, task:'BLE-подключение к ESP32', tp:35, ctxU:150, ctxM:400, tok:'140K вх / 31K вых', lim:40, limLabel:'ChatGPT: неделя' },
{ id:'a6', name:'Разработчик-3', stream:'приложение', model:'Qwen3 Coder', by:'директор: «бесплатный лимит»', live:true, task:'экран слежения по макету', tp:20, ctxU:60, ctxM:256, tok:'44K вх / 9K вых', lim:24, limLabel:'OpenRouter free: 12 из 50' },
{ id:'a7', name:'Механик-2', stream:'железо', model:'DeepSeek V3', by:'директор; заменил Kimi по лимиту', live:true, task:'замена сервопривода', tp:60, ctxU:38, ctxM:128, tok:'31K вх / 5K вых', lim:68, limLabel:'OpenRouter: баланс' },
{ id:'a8', name:'Электронщик', stream:'железо', model:'Qwen3 Coder', by:'директор: «простой расчёт»', live:true, task:'пиковый ток двух приводов', tp:45, ctxU:22, ctxM:256, tok:'18K вх / 3K вых', lim:24, limLabel:'OpenRouter free: 12 из 50' },
{ id:'a2', name:'Архитектор', stream:'общий', model:'GPT-5', by:'директор: «сложная декомпозиция»', live:false, task:'закончил: architecture.pdf', tp:100, ctxU:0, ctxM:400, tok:'210K вх / 40K вых', lim:40, limLabel:'ChatGPT: неделя' },
{ id:'a10', name:'Монтажёр', stream:'ролик', model:'Kimi', by:'директор', live:false, task:'черновик готов, ждёт одобрения', tp:100, ctxU:0, ctxM:256, tok:'70K вх / 12K вых', lim:75, limLabel:'Kimi: день' }
];
const agents = agentDefs.map((a) => {
const mine = s.chosen[a.id];
const ctxPct = Math.round(a.ctxU / a.ctxM * 100);
return Object.assign({}, a, {
model: mine || a.model,
by: mine ? (mine === 'директор подбирает…' ? 'директор ищет лучшую на OpenRouter' : 'выбрал ты · закреплено') : 'выбор: ' + a.by,
card: 'background:#0D1C35;border:1px solid ' + (a.live ? 'rgba(255,168,56,.45)' : '#1B3358') + ';border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:7px',
dot: 'flex:0 0 auto;width:10px;height:10px;border-radius:5px;background:' + (a.live ? '#FFA838;box-shadow:0 0 8px #FFA838' : '#3BEA8C'),
taskBar: bar(a.tp, '#2FE3EE'), taskPct: a.tp + '%',
ctxBar: bar(ctxPct, ctxPct > 75 ? '#FF5C6B' : '#5B8CFF'), ctx: a.ctxU + 'K/' + a.ctxM + 'K',
limBar: bar(a.lim, limCol(a.lim)), limPct: 'ост. ' + a.lim + '%',
openPicker: () => set({ picker: a.id })
});
});

const modelDefs = [
{ name:'Claude Opus', via:'подписка Claude', ctx:'200K', price:'в подписке', note:'планирование, код, судья', cat:'sub', tag:'' },
{ name:'GPT-5 Codex', via:'подписка ChatGPT', ctx:'400K', price:'в подписке', note:'код и тесты', cat:'sub', tag:'' },
{ name:'Kimi', via:'подписка / OpenRouter', ctx:'256K', price:'в подписке', note:'агентные задачи, монтаж', cat:'sub', tag:'' },
{ name:'[Новая модель A]', via:'OpenRouter', ctx:'1M', price:'бесплатно · [лимит]/день', note:'вышла [N] дней назад · сильна в UI', cat:'new', tag:'НОВАЯ · FREE' },
{ name:'[Новая модель B]', via:'OpenRouter', ctx:'256K', price:'бесплатно · [лимит]/день', note:'вышла [N] дней назад · код', cat:'new', tag:'НОВАЯ · FREE' },
{ name:'Gemini 2.5 Pro', via:'OpenRouter', ctx:'1M', price:'$[цена] / 1M', note:'дизайн, изображения, длинные документы', cat:'or', tag:'' },
{ name:'DeepSeek V3', via:'OpenRouter', ctx:'128K', price:'$[цена] / 1M', note:'расчёты, рассуждение', cat:'or', tag:'' },
{ name:'Qwen3 Coder', via:'OpenRouter', ctx:'256K', price:'бесплатно', note:'код', cat:'new', tag:'FREE' }
];
const fDefs = [['all','Все'],['new','Новые сильные · бесплатные'],['or','OpenRouter'],['sub','Подписки']];
const filters = fDefs.map(([id, label]) => ({
label,
pick: () => set({ filter: id }),
style: s.filter === id
? 'height:30px;padding:0 10px;border-radius:15px;border:1px solid #2FE3EE;background:rgba(47,227,238,.1);color:#8AF4F9;font-size:12px;font-weight:600'
: 'height:30px;padding:0 10px;border-radius:15px;border:1px solid #2B4670;background:transparent;color:#C3D2E3;font-size:12px'
}));
const models = modelDefs
.filter((m) => s.filter === 'all' || m.cat === s.filter || (s.filter === 'or' && m.via.indexOf('OpenRouter') >= 0))
.map((m) => Object.assign({}, m, {
tagStyle: m.tag ? 'font-size:10px;font-weight:700;color:#3BEA8C;border:1px solid #3BEA8C;border-radius:4px;padding:1px 4px;margin-left:4px' : 'display:none',
choose: () => set({ chosen: Object.assign({}, s.chosen, { [s.picker]: m.name }), picker: null, mode: 'manual' })
}));
const pa = agentDefs.find((a) => a.id === s.picker);

const protoDefs = [
['17:44','Владелец','','поставил задачу: штатив + приложение + ролик','you'],
['17:45','Директор', s.director, 'уточнил «SP 32» → ESP32-S3','done'],
['17:47','Архитектор','GPT-5','ТЗ и граф: 4 потока, 16 шагов','done'],
['17:48','Директор', s.director, 'собрал рой: 14 агентов, модели и причины записаны','done'],
['17:51','Судьи','3 модели','камера модулем, 2:1','done'],
['17:55','Механик-1','Kimi','лимит исчерпан → заменён DeepSeek, контекст передан','warn'],
['17:58','Судьи','4 модели + судья','Flutter, 3:1','done'],
['18:00','Ревьюер','Claude Sonnet','ошибка: SG90 слаб для 300 г','warn'],
['18:02','Владелец','','«Да, исправляй»','you'],
['18:03','Монтажёр','Kimi','черновик ролика promo-v1.mp4','done'],
['18:04','Дизайнер','Gemini 2.5 Pro','экран «Слежение» → screens.fig','live']
];
const protocol = protoDefs.slice().reverse().map(([t, who, model, what, k]) => ({
t, who, model, what,
dot: 'width:8px;height:8px;border-radius:4px;margin-top:5px;background:' + C[k]
}));

const dirDefs = [['Claude Opus','подписка Claude'],['GPT-5 Codex','подписка ChatGPT'],['Kimi','подписка Kimi / OpenRouter'],['Gemini 2.5 Pro','OpenRouter']];
const directors = dirDefs.map(([name, via]) => ({
name, via,
pick: () => set({ director: name, dirOpen: false }),
style: 'display:flex;flex-direction:column;align-items:flex-start;gap:2px;padding:8px 10px;border-radius:6px;border:1px solid ' + (s.director === name ? '#2FE3EE;background:rgba(47,227,238,.08)' : 'transparent;background:transparent') + ';color:#E6EEF7;font-size:13px;text-align:left'
}));

const segOn = 'height:32px;padding:0 12px;border:none;background:#2FE3EE;color:#03222A;font-size:12px;font-weight:700';
const segOnV = 'height:32px;padding:0 12px;border:none;background:#8F66FF;color:#FFFFFF;font-size:12px;font-weight:700';
const segOff = 'height:32px;padding:0 12px;border:none;background:transparent;color:#C3D2E3;font-size:12px';
const pillOn = 'height:28px;padding:0 10px;border-radius:6px;border:1px solid #3BEA8C;background:rgba(59,234,140,.12);color:#3BEA8C;font-size:12px;font-weight:600';
const pillOff = 'height:28px;padding:0 10px;border-radius:6px;border:1px solid #2B4670;background:transparent;color:#C3D2E3;font-size:12px';

return {
chain, tabs, steps, agents, providers, filters, models, protocol, directors,
tabMap: s.tab === 'map', tabTeam: s.tab === 'team', tabJudges: s.tab === 'judges', tabGraph: s.tab === 'graph', tabLog: s.tab === 'log', tabMemory: s.tab === 'memory',
showChat: !s.wide,
asideStyle: s.wide
? 'flex:999 1 800px;min-width:0;background:rgba(8,18,36,0.7);display:flex;flex-direction:column;position:relative'
: 'flex:1 1 400px;max-width:440px;border-left:1px solid #16294A;background:rgba(8,18,36,0.7);display:flex;flex-direction:column;position:relative',
toggleWide: () => set({ wide: !s.wide, picker: null }),
wideLabel: s.wide ? '← Вернуться к чату' : '⤢ Во весь экран',
pickerOpen: !!s.picker,
pickerName: pa ? pa.name : '',
closePicker: () => set({ picker: null }),
delegate: () => set({ chosen: Object.assign({}, s.chosen, { [s.picker]: 'директор подбирает…' }), picker: null }),
director: s.director,
dirOpen: s.dirOpen,
toggleDir: () => set({ dirOpen: !s.dirOpen }),
council: s.council,
toDirector: () => set({ council: false }),
toCouncil: () => set({ council: true }),
dirBtn: s.council ? segOff : segOn,
councilBtn: s.council ? segOnV : segOff,
placeholder: s.council ? 'Вопрос совету: каждая модель ответит отдельно, судья сведёт…' : 'Напишите директору — как в обычном чате. Картинки, видео и файлы придут сюда же.',
setAuto: () => set({ mode: 'auto' }),
setManual: () => set({ mode: 'manual' }),
autoBtn: s.mode === 'auto' ? pillOn : pillOff,
manualBtn: s.mode === 'manual' ? pillOn : pillOff,
teamHint: s.mode === 'auto'
? 'Режим «Авто»: модели ставит директор и пишет причину. Нажми на модель — поставишь свою или поручишь директору найти лучшую.'
: 'Режим «Ручной»: ты ставишь модель на каждую роль. Закреплённую директор не меняет.'
};
}
}


function el(tag,text,style){const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(style)n.style.cssText=style;return n;}
function button(text,action,kind='secondary'){const n=el('button',text);n.className='btn btn-'+kind;n.type='button';n.onclick=action;return n;}
function dialog(title,content){
 document.querySelectorAll('dialog.factory-dialog').forEach(x=>x.remove());
 const d=el('dialog');d.className='factory-dialog';
 d.append(el('h3',title));d.append(typeof content==='string'?el('p',content):content);
 d.append(button('Закрыть',()=>d.close()));d.addEventListener('close',()=>d.remove());document.body.append(d);d.showModal();queueMicrotask(()=>readOnlyControls(d));return d;
}
function unavailable(title){dialog(title,'Нет данных. Эта возможность пока не предоставляется сервером.');}
function projectMenu(anchor,action,archived=false){
 const key=anchor.getAttribute('aria-label')||'',was=document.querySelector('.project-menu');closeProjectMenu();if(was&&was.dataset.key===key)return;
 const m=el('div');m.className='project-menu';m.setAttribute('role','menu');
 for(const text of ['Новый чат в проекте','Открыть мозг проекта','Память проекта','Протокол','Команда и модели',...(L.me?.role==='member'?[]:['Лимит денег проекта…']),'Переименовать',archived?'Вернуть из архива':'В архив']){
  const b=button(text,()=>{closeProjectMenu();action(text);});if(uiReadOnly&&['В архив','Вернуть из архива'].includes(text)){b.disabled=true;b.title='Просмотр без изменений';}b.setAttribute('role','menuitem');if(text==='Удалить…')b.style.color='#FF8A95';m.append(b);
 }
 const r=anchor.getBoundingClientRect();Object.assign(m.style,{position:'fixed',left:Math.min(r.left,innerWidth-260)+'px',top:Math.min(r.bottom+4,innerHeight-400)+'px',zIndex:50});document.body.append(m);m.dataset.key=key;
 setTimeout(()=>{for(const t of ['pointerdown','mousedown','touchstart'])document.addEventListener(t,projectMenuOutside,true);document.addEventListener('keydown',projectMenuEsc,true);},0);
}
function closeProjectMenu(){document.querySelectorAll('.project-menu').forEach(n=>n.remove());for(const t of ['pointerdown','mousedown','touchstart'])document.removeEventListener(t,projectMenuOutside,true);document.removeEventListener('keydown',projectMenuEsc,true);}
function projectMenuOutside(e){const m=document.querySelector('.project-menu');if(!m){closeProjectMenu();return;}if(m.contains(e.target))return;const more=e.target.closest&&e.target.closest('.project-more');if(more&&more.getAttribute('aria-label')===m.dataset.key)return;closeProjectMenu();}
function projectMenuEsc(e){if(e.key==='Escape')closeProjectMenu();}
function enhance(root){
 root.querySelectorAll('button').forEach(b=>{
  const c=b.style.background;
  if(c.includes('47, 227, 238'))b.classList.add('is-primary');
  if(c.includes('59, 234, 140'))b.classList.add('is-success');
  if(c.includes('143, 102, 255'))b.classList.add('is-council');
  if(c.includes('255, 92, 107'))b.classList.add('is-danger');
 });
 if(!uiPreview)return;
 const nav=root.querySelector('nav');
 if(nav){
  for(const card of nav.children[2].children){
   card.style.position='relative';const b=button('⋯',()=>projectMenu(b,label=>{
    if(label==='Открыть мозг проекта')location.href='brain.html?preview=1';
    else if(label==='Команда и модели')component.setState({tab:'team'});
    else if(label==='Протокол')component.setState({tab:'log'});
    else if(label==='Память проекта')component.setState({tab:'memory'});
    else dialog(label,'Состояние макета. Данные-примеры, сервер не изменяется.');
   }));b.setAttribute('aria-label','Меню проекта');b.className='project-more';card.append(b);
  }
  for(const n of nav.children[4].children){n.tabIndex=0;n.setAttribute('role','button');n.onclick=()=>unavailable(n.textContent);}
 }
 root.querySelectorAll('a[href="#"]').forEach(a=>a.onclick=e=>{e.preventDefault();dialog(a.textContent,'Предпросмотр макета: файл-пример, без обращения к серверу.');});
 root.querySelectorAll('button').forEach(b=>{
  if(b.getAttribute('aria-label')==='Отправить')b.onclick=()=>dialog('Отправка','Предпросмотр макета: сообщение не отправлялось.');
  if(b.textContent.trim()==='Да, исправляй')b.onclick=()=>{b.textContent='✓ Принято';b.disabled=true;};
  if(b.textContent.trim()==='Нет')b.onclick=()=>{b.textContent='Отклонено';b.disabled=true;};
 });
}
afterRender=enhance;
document.addEventListener('keydown',e=>{if(e.key==='Escape'){document.querySelectorAll('.project-menu').forEach(n=>n.remove());if(!uiPreview&&component?.state.wide&&!document.querySelector('dialog[open]'))component.setState({wide:false});}});


/* Live adapters. Fixtures remain inert unless ?preview=1 is explicit. */
const L={runtime:null,providers:null,job:null,jobSteps:null,jobAgents:null,graphResult:null,csrf:null,auth:false,online:false,ws:null,convs:[],tasks:null,finance:null,decisions:[],conv:null,messages:[],selection:null,candidates:[],roles:{},protocol:[],memory:null,graph:null,council:[],errors:{},drafts:{},uploads:{},sendErrors:{},draftOwner:null,sending:new Set(),generation:0,notice:null,stream:null,cursor:0,refreshTimer:null,reconnectTimer:null,pollTimer:null,filter:'all',search:'',zoom:1,selected:null,offset:{x:0,y:0}};
const palette={project:'#2FE3EE',task:'#8F66FF',step:'#5B8CFF',model:'#3BEA8C',file:'#FFA838',decision:'#8F66FF',requirement:'#C3D2E3',source:'#5B8CFF',error:'#FF5C6B'};
const styles={card:'background:#0D1C35;border:1px solid #1B3358;border-radius:12px;padding:14px;display:flex;flex-direction:column;gap:8px',row:'display:flex;flex-wrap:wrap;gap:8px;align-items:center',muted:'color:#8FA6C0;font-size:12px;line-height:1.6',title:'font-size:13px;font-weight:600;color:#E6EEF7',input:'background:#0A1730;color:#E6EEF7;border:1px solid #2B4670;border-radius:8px;padding:9px;font:inherit;box-sizing:border-box;max-width:100%',stack:'display:flex;flex-direction:column;gap:12px'};
function n(tag,text,style){const x=document.createElement(tag);if(text!=null)x.textContent=String(text);if(style)x.style.cssText=style;return x;}
function card(title){const x=n('section',null,styles.card);if(title)x.append(n('div',title,styles.title));return x;}
function note(text){return n('div',text||'Нет данных',styles.muted);}
function empty(parent,text){parent.append(note(text||'Нет данных'));}
function errText(key){return L.errors[key]?'Нет данных: '+L.errors[key]:'Нет данных';}
function money(v){return v!=null&&v!==''&&Number.isFinite(Number(v))?'$'+Number(v).toFixed(Number(v)<.01?4:2):'нет данных';}
function arr(v){return Array.isArray(v)?v:[];}
function active(t){return t.status==='RUNNING';}
function status(s){return ({RUNNING:'в работе',COMPLETED:'готово',DONE:'готово',FAILED:'ошибка',BLOCKED:'нужно решение',STOPPED:'остановлено',WAITING:'ожидает',IDLE:'свободен'})[s]||s||'нет данных';}
function here(){const parents=arr(L.tasks).filter(t=>t.conversation_id===L.conv),ids=new Set(parents.map(t=>t.task_id));return arr(L.tasks).filter(t=>t.conversation_id===L.conv||ids.has(t.parent_task_id));}
function titleConv(c){return c?.title?.replace(/^ИИ-директор\s*[—-]\s*/,'')||c?.conversation_id||'Выберите проект';}
function convNow(){return L.convs.find(c=>c.conversation_id===L.conv);}
function action(label,fn,kind){const b=button(label,async()=>{if(b.disabled)return;b.disabled=true;b.setAttribute('aria-busy','true');try{await fn();}catch(e){dialog(label,e.message);}finally{b.disabled=false;b.removeAttribute('aria-busy');}},kind);return b;}
function missing(label,reason='Сервер пока не предоставляет эту функцию.'){const b=button(label,()=>{});b.disabled=true;b.title=reason;b.setAttribute('aria-description',reason);return b;}
function field(label,type='text',value=''){const wrap=n('label',label,styles.stack),i=n('input');i.type=type;i.value=value;i.style.cssText=styles.input;wrap.append(i);return [wrap,i];}
function safeLink(url,label,download){const a=n('a',label);try{const u=new URL(url,location.href);if(!['http:','https:'].includes(u.protocol))return note(label);a.href=u.href;a.rel='noopener noreferrer';if(download){a.download=download;a.onclick=async e=>{if(e.ctrlKey||e.metaKey||e.shiftKey)return;e.preventDefault();try{const blob=await request(u.pathname+u.search,undefined,{blob:true}),url=URL.createObjectURL(blob),link=n('a');link.href=url;link.download=download;document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(error){dialog('Скачивание',error.message);}};}else a.target='_blank';}catch{return note(label);}return a;}
// Render supported Markdown as DOM nodes only. Model text never becomes HTML.
function markdownInline(parent,text,depth=0){
 if(depth>12){parent.append(document.createTextNode(text));return;}
 const tokens=/\\([\\`*_[\]{}()#+.!>\-])|(`+)([\s\S]*?)\2|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(\*\*|__)(?=\S)([\s\S]*?\S)\6|(\*|_)(?=\S)([^\n]*?\S)\8/g;
 let at=0,m;
 while((m=tokens.exec(text))){
  {const u=(m[6]==='__'||m[8]==='_'),pre=text[m.index-1]||'',post=text[m.index+m[0].length]||'';if(u&&(/[\p{L}\p{N}_]/u.test(pre)||/[\p{L}\p{N}_]/u.test(post))){parent.append(document.createTextNode(text.slice(at,m.index+1)));at=m.index+1;tokens.lastIndex=m.index+1;continue;}}
  parent.append(document.createTextNode(text.slice(at,m.index)));
  if(m[1])parent.append(document.createTextNode(m[1]));
  else if(m[2])parent.append(n('code',m[3]));
  else if(m[4]){const link=safeLink(m[5],'');markdownInline(link,m[4],depth+1);parent.append(link);}
  else{const node=n(m[6]?'strong':'em');markdownInline(node,m[7]??m[9],depth+1);parent.append(node);}
  at=tokens.lastIndex;
 }
 parent.append(document.createTextNode(text.slice(at)));
}
function markdown(text,depth=0){
 const out=document.createDocumentFragment(),lines=String(text??'').replace(/\r\n?/g,'\n').replace(/\t/g,'    ').split('\n');
 if(depth>12){out.append(n('p',lines.join('\n')));return out;}
 const listMatch=line=>line.match(/^( *)([-+*]|\d+[.)])\s+(.*)$/);
 const fenceMatch=line=>line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
 const blockStart=line=>!line.trim()||fenceMatch(line)||listMatch(line)||/^ {0,3}#{1,6}\s/.test(line)||/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line);
 let i=0;
 while(i<lines.length){
  const line=lines[i];if(!line.trim()){i++;continue;}
  const fence=fenceMatch(line);
  if(fence){const buf=[],close=new RegExp('^ {0,3}'+fence[1][0]+'{'+fence[1].length+',}\\s*$');i++;
   while(i<lines.length&&!close.test(lines[i]))buf.push(lines[i++]);if(i<lines.length)i++;
   const pre=n('pre');pre.append(n('code',buf.join('\n')));out.append(pre);continue;}
  const heading=line.match(/^ {0,3}(#{1,6})\s+(.+?)\s*#*$/);
  if(heading){const h=n('h'+heading[1].length);markdownInline(h,heading[2]);out.append(h);i++;continue;}
  if(/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)){out.append(n('hr'));i++;continue;}
  const first=listMatch(line);
  if(first){const indent=first[1].length,ordered=/^\d/.test(first[2]),list=n(ordered?'ol':'ul');if(ordered)list.start=parseInt(first[2],10);
   while(i<lines.length){const item=listMatch(lines[i]);if(!item||item[1].length!==indent||/^\d/.test(item[2])!==ordered)break;
    const contentIndent=lines[i].length-item[3].length,content=[item[3]];i++;
    while(i<lines.length){if(!lines[i].trim()){
      let next=i+1;while(next<lines.length&&!lines[next].trim())next++;
      if(next===lines.length||lines[next].match(/^ */)[0].length<=indent)break;
      content.push('');i++;continue;
     }
     const spaces=lines[i].match(/^ */)[0].length;if(spaces<=indent)break;
     content.push(lines[i].slice(Math.min(contentIndent,spaces)));i++;
    }
    const li=n('li');li.append(markdown(content.join('\n'),depth+1));list.append(li);
    let next=i;while(next<lines.length&&!lines[next].trim())next++;
    const following=next<lines.length?listMatch(lines[next]):null;
    if(following&&following[1].length===indent&&/^\d/.test(following[2])===ordered)i=next;else break;
   }
   out.append(list);continue;
  }
  const paragraph=[line];i++;while(i<lines.length&&!blockStart(lines[i]))paragraph.push(lines[i++]);
  const p=n('p');markdownInline(p,paragraph.join('\n'));out.append(p);
 }
 return out;
}
async function request(path,body,options={}){
 if(uiReadOnly&&body!==undefined&&path!=='/api/auth/login')throw new Error('Включён просмотр без изменений');
 const headers={...(L.csrf?{'X-CSRF-Token':L.csrf}:{}),...(options.headers||{})};
 if(body!==undefined&&!options.raw)headers['Content-Type']='application/json';
 const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
 let r;try{r=await fetch(path,{signal:controller.signal,credentials:'same-origin',cache:'no-store',...options,headers,...(body===undefined?{}:{method:'POST',body:options.raw?body:JSON.stringify(body)})});}
 catch(e){L.online=false;throw new Error('Нет связи с фабрикой');}finally{clearTimeout(timeout);}
 if(r.status===401){L.auth=false;L.runtime=null;L.providers=null;L.job=null;L.jobSteps=null;L.jobAgents=null;L.graphResult=null;L.ws=null;L.convs=[];L.tasks=null;L.messages=[];L.memory=null;L.graph=null;L.protocol=[];L.council=[];L.selection=null;stopStream();throw new Error('Требуется вход');}
 if(!r.ok){let msg='Ошибка '+r.status;try{msg=(await r.json()).error||msg;}catch{}throw new Error(msg);}
 return options.blob?r.blob():r.json();
}
function stopStream(){L.stream?.close();L.stream=null;clearTimeout(L.reconnectTimer);clearTimeout(L.refreshTimer);}

function connectStream(){
 if(!L.auth||L.stream)return;
 const s=new EventSource('/api/stream');L.stream=s;L.streamState='connecting';
 s.onopen=()=>{L.streamState='open';};
 s.onmessage=e=>{
  let event;try{event=JSON.parse(e.data);}catch{return;}
  if(e.lastEventId)L.cursor=e.lastEventId;
  if(event.type==='stream.ready'){L.streamState='open';return;}
  if(event.type==='step.replaced')L.notice='Исполнитель заменён — подробности в протоколе';
  if(event.type==='job.awaiting_owner')L.notice='Нужно твоё решение';
  if(event.type==='job.done')L.notice='Задание завершено — открой его проект';
  clearTimeout(L.refreshTimer);L.refreshTimer=setTimeout(()=>refreshLive(),300);
 };
 // Do not close/recreate: the browser resumes with its Last-Event-ID header.
 s.onerror=()=>{L.streamState='reconnecting';};
}


async function checkUiVersion(force){try{const r=await request('/api/runtime/identity');if(!r?.ui_version)return;if(!L.uiVersion){L.uiVersion=r.ui_version;return;}if(r.ui_version!==L.uiVersion){if(force){location.reload();return;}const f=document.activeElement,busy=(f&&f.matches&&f.matches('input,textarea')&&f.value)||document.querySelector('dialog[open]');if(!busy)location.reload();}}catch{}}
setInterval(checkUiVersion,30000);
async function refreshLive(){
 const generation=++L.generation,cid=L.conv,scope=component.state.scope==='factory'?'factory':'project';
 const specs=[['ws','/api/owner/workspace'],['convs','/api/chat/conversations'],['tasks','/api/tasks'],['finance','/api/finance'],['decisions','/api/decisions'],['runtime','/api/runtime/status'],['providers','/api/providers/limits']];if(L.me?.role==='owner')specs.push(['users','/api/users']);
 if(cid)for(const [key,path] of [['messages','chat/messages?view=work&'],['selectionResult','chat/model-selection?'],['protocol','protocol?'],['memory','project-memory?'],['council','council?']])specs.push([key,'/api/'+path+'conversation_id='+encodeURIComponent(cid)]);
 if(cid||scope==='factory')specs.push(['graphResult','/api/knowledge-graph?scope='+scope+(cid?'&conversation_id='+encodeURIComponent(cid):'')]);
 const priorTasks=arr(L.tasks),results=await Promise.allSettled(specs.map(([,p])=>request(p)));
 if(generation!==L.generation)return;
 if(!L.auth){renderLive();return;}
 for(let i=0;i<specs.length;i++){const key=specs[i][0],r=results[i];if(r.status==='fulfilled'){L[key]=r.value;delete L.errors[key];}else{L[key]=null;L.errors[key]=r.reason.message;}}
 {const off=new Set(arr(L.users?.users).filter(u=>u.disabled).map(u=>u.login));L.convs=arr(L.convs).filter(c=>c.kind!=='agent'&&!(c.owner_login&&off.has(c.owner_login)));if(L.conv&&!L.convs.some(c=>c.conversation_id===L.conv))L.conv=null;}L.convs=L.convs.map(c=>c.owner_login&&L.me?.role==='owner'&&c.owner_login!==L.me.login?{...c,title:(c.title||'ИИ-директор')+' — сотрудник '+c.owner_login}:c);L.decisions=arr(L.decisions);L.messages=arr(L.messages);L.protocol=arr(L.protocol);L.protocolFor=L.errors.protocol?null:cid;L.council=arr(L.council);
 L.selection=L.selectionResult?.selection||null;L.roles=L.selectionResult?.roles||{};L.candidates=arr(L.selectionResult?.candidates);L.graph=graphAdapter(L.graphResult);
 if(L.errors.graphResult)L.errors.graph=L.errors.graphResult;else delete L.errors.graph;
 L.online=results.some(r=>r.status==='fulfilled');
 for(const t of arr(L.tasks)){const prev=priorTasks.find(x=>x.task_id===t.task_id);if(prev&&prev.status!==t.status){if(['COMPLETED','DONE'].includes(t.status))L.notice=(t.title||t.task_id)+' — готово';else if(['BLOCKED','FAILED','STOPPED'].includes(t.status))L.notice=(t.title||t.task_id)+' — '+status(t.status);}}
 if(!L.conv&&L.convs.length){const wanted=new URLSearchParams(location.search).get('conversation_id')||L.ws?.selected_conversation_id;return openConversation(L.convs.some(c=>c.conversation_id===wanted)?wanted:L.convs[0].conversation_id,false);}
 const jobs=projectJobs();if(!jobs.some(t=>t.task_id===L.job))L.job=jobs[0]?.task_id||null;{const run=jobs.find(active);if(run&&run.task_id!==L.lastRun){L.lastRun=run.task_id;L.job=run.task_id;}}
 L.jobSteps=null;L.jobAgents=null;
 if(L.job){
  const job=L.job,views=await Promise.allSettled(['steps','agents'].map(v=>request('/api/jobs/'+encodeURIComponent(job)+'/'+v)));
  if(generation!==L.generation||cid!==L.conv||job!==L.job)return;
  for(let i=0;i<2;i++){const key=i?'jobAgents':'jobSteps',r=views[i];if(r.status==='fulfilled'){L[key]=r.value;delete L.errors[key];}else{L.errors[key]=r.reason.message;}}
 }
 const focused=document.activeElement,typing=focused&&focused.closest('#factory-root')&&focused.matches('input,textarea,select');
 if((!typing||focused.id==='msg')&&!document.querySelector('#factory-root details[open]'))renderLive();
 connectStream();
}

async function openConversation(id,persist=true){
 L.conv=id;L.job=null;L.jobSteps=null;L.jobAgents=null;L.graphResult=null;L.generation++;L.messages=[];L.selection=null;L.selectionResult=null;L.protocol=[];L.protocolFor=null;L.memory=null;L.graph=null;L.council=[];L.selected=null;L.errors={};L.search='';L.filter='all';
 const u=new URL(location.href);u.searchParams.set('conversation_id',id);history.replaceState(null,'',u);renderLive();
 if(persist&&!uiReadOnly){const c=convNow();try{L.selectionQueue=(L.selectionQueue||Promise.resolve()).catch(()=>{}).then(()=>request('/api/owner/selection',{project_id:c?.project_id||null,conversation_id:id}));await L.selectionQueue;}catch(e){L.notice='Выбор открыт, но не сохранён на сервере: '+e.message;}}
 return refreshLive();
}
async function startLive(){
 try{const a=await request('/api/auth/status');L.csrf=a.csrf||null;L.auth=a.authenticated||a.auth_enabled===false;L.online=true;L.me={login:a.login||'',role:a.role||'',display_name:a.display_name||''};if(L.auth){const owner=JSON.stringify([L.me.role,L.me.login]);if(L.draftOwner!==null&&L.draftOwner!==owner){L.drafts={};L.uploads={};L.sendErrors={};L.conv=null;}L.draftOwner=owner;}}
 catch(e){L.errors.auth=e.message;L.online=false;L.auth=false;}
 renderLive();if(L.auth){connectStream();await refreshLive();if(!L.pollTimer)L.pollTimer=setInterval(()=>{if(L.auth&&!document.hidden)refreshLive();},30000);await firstKey();}
}
async function firstKey(){
 // Первый вход владельца в новую фабрику: ключа ещё нет — сразу просим его.
 if(L.keyAsked||L.me?.role!=='owner'||uiReadOnly||uiPreview)return;L.keyAsked=true;
 try{const k=await request('/api/settings/openrouter-key?check=0');if(!k.saved&&k.can_change)await keyDialog();}catch{}
}
function renderLogin(){
 const root=document.getElementById('factory-root');root.replaceChildren();const outer=n('div',null,'min-height:100vh;display:grid;place-items:center;background:#060E1C;color:#E6EEF7;font-family:Inter,system-ui');
 const form=n('form',null,styles.card+';width:340px;max-width:90vw');form.append(n('h2','Вход в AISI Factory'));
 const [lwrap,lg]=field('Логин (для сотрудника; владелец может оставить пустым)','text');lg.autocomplete='username';form.append(lwrap);const [wrap,pw]=field('Пароль','password');pw.autocomplete='current-password';form.append(wrap);const error=note(L.errors.auth||(!L.online?'Нет связи с фабрикой':''));error.setAttribute('role','alert');form.append(error);
 const submit=button('Войти',()=>{},'primary');submit.type='submit';submit.onclick=null;form.append(submit);
 form.onsubmit=async e=>{e.preventDefault();submit.disabled=true;try{const a=await request('/api/auth/status');L.csrf=a.csrf;const body={password:pw.value,csrf:L.csrf};if(lg.value.trim())body.login=lg.value.trim();const r=await request('/api/auth/login',body);pw.value='';if(!r.ok)throw new Error(r.error||'Вход не выполнен');await startLive();}catch(x){pw.value='';error.textContent=x.message;}finally{submit.disabled=false;}};
 if(!L.online)form.append(action('Повторить',startLive));outer.append(form);root.append(outer);
}
function profileDialog(){
 const box=n('div',null,styles.stack),o=L.ws?.owner||{},[lw,login]=field('Логин','text',o.login||''),[nw,name]=field('Имя','text',o.display_name||'');box.append(lw,nw);
 const d=dialog('Профиль',box);
 if(L.me?.role==='owner'){box.append(button('Сотрудники',()=>usersDialog()),button('Ключ OpenRouter',()=>keyDialog()),button('Обновления и общий лимит',()=>selfhostedDialog()));}
 box.append(action('Сохранить',async()=>{await request('/api/owner/profile',{login:login.value.trim(),display_name:name.value.trim()});d.close();await refreshLive();},'primary'));
 box.append(action('Выйти',async()=>{await request('/api/auth/logout',{});L.auth=false;L.runtime=null;L.providers=null;L.job=null;L.jobSteps=null;L.jobAgents=null;L.graphResult=null;L.ws=null;L.convs=[];L.tasks=null;L.drafts={};L.uploads={};L.sendErrors={};L.draftOwner=null;stopStream();d.close();renderLive();}));
}
async function rolesDialog(){
 const box=n('div',null,styles.stack);dialog('Инструкции ролей',box);box.append(note('Загружаю…'));
 let r;try{r=await request('/api/factory/roles');}catch(e){box.replaceChildren(note('Нет данных: '+e.message));return;}
 box.replaceChildren(note('Роли, по которым директор раздаёт шаги. Модель для роли: сначала планка качества, затем самая дешёвая из прошедших — или та, что закрепил ты.'));
 const fl=f=>Object.entries(f||{}).filter(([k])=>k!=='strict').map(([k,v])=>({intelligence:'интеллект',engineering:'инженерия',design_elo:'дизайн (Elo)'}[k]||k)+' ≥ '+v).join(', ')+(f?.strict?' · строго':' · мягко');
 for(const x of arr(r.roles)){const c=card(x.title);c.append(note(x.text),note('Планка: '+fl(x.floor)),note('Модели: '+(x.owner_models.length?x.owner_models.join(', ')+' (закреплены тобой)':x.choice)));c.append(button('Выбрать модели для роли',()=>picker(x.role)));box.append(c);}
}
async function toolsDialog(){
 const box=n('div',null,styles.stack);dialog('Инструменты',box);box.append(note('Загружаю…'));
 let r;try{r=await request('/api/factory/tools');}catch(e){box.replaceChildren(note('Нет данных: '+e.message));return;}
 box.replaceChildren(note('Инструменты, которыми исполнители пользуются в шагах. Счётчик — сколько раз фабрика их уже вызывала.'));
 for(const t of arr(r.tools)){const c=card(t.title);c.append(note(t.text),note('Вызовов: '+t.used+(t.failed?' · с ошибкой: '+t.failed:'')+(t.last_used?' · последний: '+new Date(t.last_used).toLocaleString('ru-RU'):'')));box.append(c);}
}
async function usersDialog(){
 const box=n('div',null,styles.stack);dialog('Сотрудники',box);box.append(note('Загружаю…'));
 let users=[],spend={};
 try{users=arr((await request('/api/users')).users);for(const u of arr((await request('/api/spend/by-user')).users))spend[u.actor]=u;}catch(e){box.replaceChildren(note('Нет данных: '+e.message));return;}
 box.replaceChildren(note('Сотрудник видит только свои проекты и работает за счёт твоего ключа OpenRouter. Лимит расходов в месяц ставишь ты.'));
 for(const u of users.filter(u=>u.role!=='owner')){
  const c=card((u.display_name||u.login)+' · '+u.login+(u.disabled?' · отключён':''));
  c.append(note('Потрачено в этом месяце: '+money(spend[u.login]?.month_upper_usd||0)+' · лимит: '+(u.spend_limit_usd==null?'нет':money(u.spend_limit_usd))));
  const [lw,lim]=field('Лимит, $ в месяц','number',u.spend_limit_usd??'');lim.min='0';lim.step='1';c.append(lw);
  c.append(action('Поставить лимит',async()=>{await request('/api/users',{action:'limit',login:u.login,spend_limit_usd:Number(lim.value)});await usersDialog();},'primary'));
  const [pw2,np]=field('Новый пароль','password');np.autocomplete='new-password';c.append(pw2);
  c.append(action('Сменить пароль',async()=>{await request('/api/users',{action:'password',login:u.login,password:np.value});np.value='';await usersDialog();}));
  c.append(action(u.disabled?'Включить':'Отключить',async()=>{await request('/api/users',{action:u.disabled?'enable':'disable',login:u.login});await usersDialog();}));
  box.append(c);
 }
 const add=card('Новый сотрудник'),[a1,lg]=field('Логин','text'),[a2,nm]=field('Имя','text'),[a3,pw]=field('Пароль (не короче 10 знаков)','password');pw.autocomplete='new-password';
 add.append(a1,a2,a3,action('Создать',async()=>{await request('/api/users',{action:'create',login:lg.value.trim(),display_name:nm.value.trim(),password:pw.value});pw.value='';await usersDialog();},'primary'));box.append(add);
}
async function selfhostedDialog(){
 const box=n('div',null,styles.stack);dialog('Обновления и общий лимит',box);
 let result;try{result=await request('/api/settings/selfhosted');}catch(e){box.append(note('Недоступно: '+e.message));return;}
 box.append(note('Общий потолок расходов сохраняется между перезапусками. Это сумма всех оплаченных и ещё не подтверждённых вызовов.'));
 const [wrap,limit]=field('Общий потолок, $','number',result.total_cap_usd);limit.min='0';limit.max='10000';limit.step='0.01';box.append(wrap);
 box.append(action('Сохранить потолок',async()=>{await request('/api/settings/selfhosted',{action:'limit',total_cap_usd:limit.value});await selfhostedDialog();},'primary'));
 box.append(note(result.updates?.message||'Обновления ещё не проверялись'));
 box.append(action('Проверить обновления',async()=>{const r=await request('/api/settings/selfhosted',{action:'update'});box.append(note(r.message));}));
 box.append(note('Применяется только подписанный выпуск. При неудачном запуске возвращается предыдущая версия. Проверка не вызывает ИИ-модели.'));
}
async function keyDialog(){
 const box=n('div',null,styles.stack);dialog('Ключ OpenRouter',box);box.append(note('Проверяю ключ…'));
 let s;try{s=await request('/api/settings/openrouter-key');}catch(e){box.replaceChildren(note('Нет данных: '+e.message));return;}
 box.replaceChildren(note(s.saved?('Сохранён ключ …'+(s.last4||'????')+(s.credits?' · остаток '+money(s.credits.remaining_usd)+' (пополнено '+money(s.credits.total_usd)+', потрачено '+money(s.credits.used_usd)+')':'')):'Ключ не сохранён — фабрика не может вызывать платные модели.'));
 if(s.credits_error)box.append(note('OpenRouter: '+s.credits_error));
 if(s.saved)box.append(action('Использовать сохранённый',async()=>{await request('/api/settings/openrouter-key',{action:'keep'});await keyDialog();}));
 const [kw,k]=field('Новый ключ (sk-or-…)','password');k.autocomplete='off';box.append(kw);
 box.append(note('Новый ключ сначала проверяется у OpenRouter и только потом сохраняется. Сам ключ нигде не показывается.'));
 box.append(action('Проверить и сохранить',async()=>{const v=k.value;k.value='';await request('/api/settings/openrouter-key',{action:'set',key:v});await keyDialog();},'primary'));
}
function newProject(){
 const box=n('div',null,styles.stack),[wrap,input]=field('Название');input.maxLength=80;box.append(wrap);const d=dialog('Новый проект',box);
 box.append(action('Создать',async()=>{if(!input.value.trim())throw new Error('Введите название');const p=await request('/api/owner/projects',{name:input.value.trim()});d.close();await refreshLive();await openConversation(p.conversation_id);},'primary'));input.focus();
}
function renderLive(){
 if('mode' in component.state&&L.selection)component.state.mode=L.selection.executor_mode;
 if(!L.auth){renderLogin();return;}
 const oldFeed=document.getElementById('live-feed'),feedPos=oldFeed?.scrollTop||0,feedBottom=!oldFeed||oldFeed.scrollHeight-oldFeed.scrollTop-oldFeed.clientHeight<80;
 const focus=document.activeElement?.id,selection=document.activeElement?.selectionStart,selectionEnd=document.activeElement?.selectionEnd,sy=scrollY,frag=document.createDocumentFragment(),scope=component.renderVals();
 for(const k of ['chain','steps','agents','providers','models','protocol','directors'])if(k in scope)scope[k]=[];
 scope.dirOpen=false;scope.picker=null;scope.director=L.selection?.director_model||'выбирает фабрика';
 const t=document.getElementById('factory-template');for(const c of t.content.childNodes)frag.append(cloneBound(c,scope));
 const root=n('div');root.append(frag);if(location.pathname.endsWith('brain.html'))renderBrainLive(root);else renderAppLive(root);
 root.querySelectorAll('a[href="Main.dc.html"]').forEach(a=>a.href='app.html?conversation_id='+encodeURIComponent(L.conv||''));
 root.querySelectorAll('a[href="Brain.dc.html"]').forEach(a=>a.href='brain.html?conversation_id='+encodeURIComponent(L.conv||''));
 const host=document.getElementById('factory-root');readOnlyControls(root);host.replaceChildren(...root.childNodes);enhance(host);const feed=document.getElementById('live-feed');if(feed)feed.scrollTop=feedBottom?feed.scrollHeight:feedPos;
 if(focus){const x=document.getElementById(focus);x?.focus({preventScroll:true});if(typeof selection==='number')try{x.setSelectionRange(selection,selectionEnd??selection);}catch{}}
 scrollTo(0,sy);
}
function renderAppLive(root){
 const header=root.querySelector('header'),h=header.children;
 const shell=header.parentElement;shell.style.minHeight='100vh';shell.style.height='100dvh';shell.style.overflow='hidden';const body=header.nextElementSibling;body.style.minHeight='0';body.style.flexWrap='nowrap';
 h[0].querySelector('div>div:last-child>div:last-child')?.replaceChildren(document.createTextNode('рабочее пространство · v0.9.6'));h[0].style.cursor='pointer';h[0].title='На главную';h[0].onclick=()=>{location.href='/'+(uiReadOnly?'?readonly=1':'');};
 const runtime=L.runtime,busy=!!(runtime?.connected&&runtime.jobs_running>0),dotColor=runtime?.connected?'#3BEA8C':'#FF5C6B';h[2].replaceChildren();{const dot=n('span',null,'width:8px;height:8px;border-radius:4px;background:'+dotColor+';box-shadow:0 0 8px '+dotColor);if(busy)dot.className='live';h[2].append(dot,document.createTextNode(runtime?.connected?(busy?'Сервер: '+plural(runtime.jobs_running,'задание','задания','заданий')+' · '+plural(runtime.agents_working??0,'агент работает','агента работают','агентов работают'):'Сервер: на связи · заданий нет'):(L.errors.runtime?'Состояние сервера: нет данных':'Сервер: нет связи')));}h[2].style.color=dotColor;h[2].style.cursor='pointer';h[2].title='Открыть процесс';h[2].onclick=()=>{component.state.tab='map';component.state.wide=false;renderLive();};
 const credits=arr(L.providers?.providers).find(p=>p.provider==='openrouter'),free=arr(L.providers?.providers).find(p=>p.provider==='openrouter-free');h[3].textContent='Лимиты: OpenRouter '+(credits?.remaining_usd!=null?money(credits.remaining_usd)+' · точно':credits?.status||'нет данных')+(free?.remaining_estimate!=null?' · free ≈ '+free.remaining_estimate:'');h[3].style.cursor='pointer';h[3].onclick=financeDialog;
 {const nm=(L.ws?.owner?.display_name||L.me?.display_name||'Профиль').trim(),parts=nm.split(/\s+/),ini=((parts[0]||'')[0]||'')+((parts[1]||'')[0]||'');h[4].replaceChildren(n('span',ini.toUpperCase()||'?','width:30px;height:30px;border-radius:15px;background:#16294A;display:inline-flex;align-items:center;justify-content:center;font-weight:600;font-size:12px'),document.createTextNode(parts[0]||nm));h[4].style.display='flex';h[4].style.alignItems='center';h[4].style.gap='8px';h[4].style.cursor='pointer';}h[4].tabIndex=0;h[4].setAttribute('role','button');h[4].onclick=profileDialog;h[4].onkeydown=e=>{if(e.key==='Enter')profileDialog();};
 const nav=root.querySelector('nav');nav.style.overflowY='auto';nav.style.flexShrink='0';nav.children[0].onclick=newProject;const list=nav.children[2];list.replaceChildren();
 const grouped=new Map(arr(L.ws?.projects).map(p=>[p.project_id,{...p,conversations:[]}]));
 for(const c of L.convs){const key=c.project_id||'general';if(!grouped.has(key))grouped.set(key,{project_id:c.project_id,name:c.project_id?'Проект':'Общий диалог',conversations:[]});grouped.get(key).conversations.push(c);}
 const archive=n('details');archive.id='project-archive';const archiveList=n('div',null,styles.stack);archive.append(n('summary','Архив ('+[...grouped.values()].filter(p=>p.archived).length+')'),archiveList);
 for(const p of grouped.values()){
 const c=card(p.name),heading=button(p.name,()=>{const cid=p.conversations.find(v=>v.kind==='director')?.conversation_id||p.conversations[0]?.conversation_id;if(cid)openConversation(cid);});heading.style.cssText=styles.title+';background:transparent;border:0;text-align:left;cursor:pointer;padding:0 25px 0 0';heading.setAttribute('aria-label','Открыть проект '+p.name);heading.disabled=!p.conversations.length;c.firstChild.replaceWith(heading);c.style.position='relative';c.style.padding='10px';if(p.conversations.some(x=>x.conversation_id===L.conv)){c.style.borderColor='rgba(47,227,238,.45)';c.style.background='#0E2140';}
 const menu=button('⋯',()=>projectMenu(menu,label=>projectAction(label,p),p.archived));menu.className='project-more';menu.setAttribute('aria-label','Меню проекта '+p.name);c.append(menu);{const ids=new Set(p.conversations.map(v=>v.conversation_id)),parents=arr(L.tasks).filter(t=>ids.has(t.conversation_id)),pids=new Set(parents.map(t=>t.task_id)),kids=arr(L.tasks).filter(t=>pids.has(t.parent_task_id)),roles=new Set(kids.map(t=>t.factory_role||t.agent_role).filter(Boolean)),run=parents.find(active);let meta=parents.length?(roles.size?roles.size+' '+(roles.size===1?'агент':roles.size<5?'агента':'агентов')+' · ':'')+'заданий: '+parents.length:'заданий пока нет';const m=n('div',null,'font-size:11px;color:'+(run?'#3BEA8C':'#8FA6C0')+';display:flex;align-items:center;gap:6px;margin-top:2px');if(run){const rk=kids.filter(t=>t.parent_task_id===run.task_id),done=rk.filter(t=>['DONE','COMPLETED'].includes(t.status)).length;const d=n('span',null,'width:7px;height:7px;border-radius:4px;background:#3BEA8C');d.className='live';m.append(d);meta='идёт · шаг '+Math.min(done+1,rk.length||1)+' из '+(rk.length||'?');}if(p.budget_usd!=null)meta+=' · лимит '+money(p.budget_usd)+(p.spent_usd!=null?' (потрачено '+money(p.spent_usd)+')':'');m.append(document.createTextNode(meta));c.append(m);}
 for(const [index,v] of p.conversations.entries()){const duplicate=titleConv(v).trim().toLocaleLowerCase()===String(p.name).trim().toLocaleLowerCase();if(duplicate&&p.conversations.length===1)continue;const label=duplicate?'Диалог с директором'+(p.conversations.length>1?' '+(index+1):''):titleConv(v);const vr=arr(L.tasks).some(t=>t.conversation_id===v.conversation_id&&active(t)),b=button('',()=>openConversation(v.conversation_id));b.append(n('span',null,'display:inline-block;width:6px;height:6px;border-radius:3px;margin-right:7px;vertical-align:middle;background:'+(vr?'#FFA838':'#4A5F7A')),document.createTextNode(label));b.style.textAlign='left';b.style.fontSize='12px';if(v.conversation_id===L.conv)b.style.background='#132B52';c.append(b);}
 if(!p.conversations.length)c.append(note('Нет диалогов'));if(p.archived){c.append(action('Вернуть из архива',()=>archiveProject(p,false)));archiveList.append(c);}else list.append(c);}
  if(!archiveList.children.length)archiveList.append(note('Архив пуст'));list.append(archive);
 if(!grouped.size)empty(list,errText('ws'));
 [...nav.children[4].children].forEach((x,i)=>{x.tabIndex=0;x.setAttribute('role','button');const fn=[()=>{component.state.tab='memory';renderLive();},()=>picker('director'),financeDialog,rolesDialog,toolsDialog][i];x.onclick=fn;x.onkeydown=e=>{if(e.key==='Enter')fn();};});
 const main=root.querySelector('main');
 if(main){main.style.minHeight='0';const head=main.children[0],feed=main.children[1],composer=main.children[2];
 head.classList.add('chat-heading');composer.classList.add('chat-composer');{const cv=convNow(),pr=arr(L.ws?.projects).find(p=>p.project_id&&p.project_id===cv?.project_id),job=projectJobs().find(t=>t.task_id===L.job);head.children[0].children[0].textContent=pr?.name||(cv&&!cv.project_id?'Общий диалог':titleConv(cv));head.children[0].children[1].textContent=job?'задание '+String(job.task_id).replace(/^director-msg-/,'').slice(0,8).toUpperCase():'';}
 const ts=here(),steps=selectedSteps();head.children[0].lastElementChild.textContent=({STOPPED:'остановлено · ',FAILED:'ошибка · ',BLOCKED:'нужно решение · '}[projectJobs().find(t=>t.task_id===L.job)?.status]||'')+(steps.length?'выполнено '+steps.filter(x=>['DONE','COMPLETED'].includes(x.status)).length+' из '+steps.length+' шагов'+((r=>r.length?' · сейчас: '+r.map(x=>roleName(x.factory_role,x.agent_role)+(x.calls?' ('+plural(x.calls,'обращение','обращения','обращений')+')':'')).join(', '):'')(steps.filter(x=>x.status==='RUNNING'))):(ts.some(active)?'директор составляет план':'заданий пока нет'));
 const chain=head.children[1];chain.replaceChildren();{const sample=component.renderVals().chain?.[0]||{},running=ts.some(active),dm=L.selection?.director_model||'авто: планка, затем дешёвая',b=n('div',null,sample.box);b.tabIndex=0;b.setAttribute('role','button');b.style.cursor='pointer';b.style.borderColor='#2FE3EE';b.append(n('div','Д',sample.badge),n('div','ИИ-директор','font-size:12px;font-weight:600;white-space:nowrap'),n('div',dm,styles.muted),n('div',running?'ведёт задание':'ждёт задачу','font-size:11px;color:'+(running?'#FFA838':'#3BEA8C')));b.title='Модель директора';b.onclick=()=>picker('director');chain.append(b);}for(const t of steps){const role=roleName(t.factory_role,t.agent_role)||t.title||'Шаг',sample=component.renderVals().chain?.[0]||{},b=n('div',null,sample.box);b.tabIndex=0;b.setAttribute('role','button');b.style.cursor='pointer';b.append(n('div',role.slice(0,2).toUpperCase(),sample.badge),n('div',role,'font-size:12px;font-weight:600;white-space:nowrap'),n('div',t.model||'модель: нет данных',styles.muted),n('div',status(t.status),'font-size:11px;font-weight:600;color:'+stepColor(t.status)));b.style.borderColor=stepColor(t.status);b.title=t.reason||'';b.onclick=()=>{component.state.tab='map';L.openSteps=L.openSteps||new Set();L.openSteps.add(t.task_id);renderLive();};b.onkeydown=e=>{if(e.key==='Enter')b.click();};chain.append(b);}
 
 feed.replaceChildren();feed.style.overflowY='auto';feed.style.minHeight='0';feed.id='live-feed';renderMessages(feed);renderDecisions(feed);renderComposer(composer);}
 const aside=root.querySelector('aside');aside.style.overflowY='auto';aside.style.minHeight='0';while(aside.children.length>1)aside.lastElementChild.remove();
  const tabs=aside.firstElementChild,wideButton=tabs.lastElementChild,tabButtons=[...tabs.querySelectorAll('button')].filter(b=>b!==wideButton),strip=n('div');
  tabs.className='panel-toolbar';strip.className='panel-tabs';strip.setAttribute('aria-label','Разделы проекта');
  tabButtons.forEach((b,i)=>{b.setAttribute('aria-current',String(['map','team','judges','graph','log','memory'][i]===component.state.tab));strip.append(b);});
  tabs.replaceChildren(strip);wideButton.id='panel-expand';wideButton.className='panel-expand';wideButton.textContent=component.state.wide?'← Назад к проекту':'⤢ Во весь экран';tabs.append(wideButton);
  if(component.state.wide){header.inert=true;nav.inert=true;aside.classList.add('panel-fullscreen');aside.setAttribute('aria-label','Раздел проекта на всё окно');}
  queueMicrotask(()=>strip.querySelector('[aria-current="true"]')?.scrollIntoView({block:'nearest',inline:'nearest'}));
 const panel=n('div',null,'padding:14px;'+styles.stack);panel.id='live-panel';aside.append(panel);renderPanelLive(panel);
 if(L.notice){if(L.noticeShown!==L.notice){L.noticeShown=L.notice;clearTimeout(L.noticeTimer);L.noticeTimer=setTimeout(()=>{L.notice=null;L.noticeShown=null;renderLive();},10000);}const notice=n('div',null,'padding:8px 22px;background:#132B52;color:#FFA838;font-size:13px;display:flex;justify-content:space-between;gap:12px;align-items:center');notice.append(n('span',L.notice));const x=button('✕',()=>{L.notice=null;L.noticeShown=null;renderLive();});x.style.cssText='background:transparent;border:0;color:#8FA6C0;cursor:pointer;font-size:14px';x.title='Скрыть';notice.append(x);notice.setAttribute('role','status');header.after(notice);}
 {const rb=button('⟳ Обновить',async()=>{rb.disabled=true;rb.textContent='обновляю…';try{await checkUiVersion(true);await refreshLive();}finally{rb.disabled=false;rb.textContent='⟳ Обновить';}});rb.title='Заново загрузить данные с сервера (и новую версию интерфейса, если вышла)';rb.style.cssText='margin-left:10px;font-size:12px;padding:5px 10px;border:1px solid #23406B;border-radius:8px;background:transparent;color:#C3D2E3;cursor:pointer';const srv=h[2];if(srv&&!srv.parentElement.querySelector('.refresh-btn')){rb.classList.add('refresh-btn');srv.after(rb);}}
}
async function archiveProject(p,archived){
 if(uiReadOnly)return;
 await request('/api/owner/projects/archive',{project_id:p.project_id,archived});await refreshLive();renderLive();
}
function projectAction(label,p){
 if(label==='В архив'||label==='Вернуть из архива'){archiveProject(p,label==='В архив').catch(e=>dialog(label,e.message));return;}
 const cid=p.conversations?.[0]?.conversation_id;
 if(label==='Открыть мозг проекта'){if(cid)location.href='brain.html?conversation_id='+encodeURIComponent(cid)+(uiReadOnly?'&readonly=1':'');else unavailable(label);return;}
 if(label==='Новый чат в проекте'){if(!p.project_id){dialog(label,'Это общий диалог, не проект. Создайте проект: «+ Новый проект».');return;}const box=n('div',null,styles.stack),[w,inp]=field('Название чата (можно пусто)','text','');box.append(w,action('Создать',async()=>{const r=await request('/api/owner/projects/conversation',inp.value.trim()?{project_id:p.project_id,title:inp.value.trim()}:{project_id:p.project_id});d.close();await refreshLive();openConversation(r.conversation_id);},'primary'));const d=dialog(label,box);return;}
 if(label==='Переименовать'){if(!p.project_id){dialog(label,'Общий диалог переименовать нельзя.');return;}const box=n('div',null,styles.stack),[w,inp]=field('Новое название проекта','text',p.name||'');box.append(w,action('Сохранить',async()=>{const v=inp.value.trim();if(!v)throw new Error('Введите название');await request('/api/owner/projects/rename',{project_id:p.project_id,name:v});d.close();await refreshLive();renderLive();},'primary'));const d=dialog(label,box);return;}
 if(label==='Лимит денег проекта…'){if(!p.project_id){dialog(label,'У общего диалога нет своего лимита — действует общий потолок фабрики.');return;}const box=n('div',null,styles.stack),[w,inp]=field('Лимит проекта, $ (пусто — без своего лимита)','number',p.budget_usd??'');inp.min='0';inp.step='0.5';
  box.append(note('Потрачено в проекте: '+(p.spent_usd!=null?money(p.spent_usd):'$0.00')+'. Когда лимит кончится, фабрика остановит платные вызовы этого проекта и напишет об этом в чат — деньги сверх лимита не тратятся.'),w,action('Сохранить',async()=>{const raw=inp.value.trim(),v=raw===''?null:Number(raw);if(v!==null&&(!Number.isFinite(v)||v<0))throw new Error('Проверьте сумму');await request('/api/owner/projects/budget',{project_id:p.project_id,budget_usd:v});d.close();await refreshLive();renderLive();},'primary'));const d=dialog(label,box);return;}
 const tabs={'Память проекта':'memory','Протокол':'log','Команда и модели':'team'};
 if(tabs[label]){if(!cid){dialog(label,'У этого проекта пока нет диалога.');return;}component.state.tab=tabs[label];openConversation(cid);return;}unavailable(label);
}
function splitDirectorResult(text){
 const lines=String(text||'').split('\n');let fence=null,cut=-1;
 const service=/^(?:Пояснения к тексту|Объ[её]м\s*\(расч[её]т\)|Ограничения|Модель директора|Проверил результат|Исполнители|Модели)(?:\s*[:：]|\s*$)/iu;
 for(let i=0;i<lines.length;i++){
  const marker=lines[i].trim().match(/^(`{3,}|~{3,})/);
  if(marker){if(!fence)fence=marker[1][0];else if(fence===marker[1][0])fence=null;continue;}
  if(fence)continue;
  const plain=lines[i].trim().replace(/^#{1,6}\s*/,'').replace(/\*\*/g,'');
  if(service.test(plain)||/^(?:[-*]\s*)?tool-[\w-]+(?:\s|:)/iu.test(plain)){cut=i;break;}
 }
 const result=(cut<0?lines:lines.slice(0,cut)).join('\n').replace(/^\s*(?:#{1,6}\s*)?(?:\*\*)?Результат задачи(?:\*\*)?\s*\n+/iu,'').replace(/(?:\n\s*---\s*)+$/u,'').trim();
 // A response containing only service text must remain readable.
 return cut>=0&&result?{result,verification:lines.slice(cut).join('\n')}:{result:String(text||''),verification:''};
}

function renderMessages(feed){
 if(!L.messages.length){if(L.errors.messages)empty(feed,errText('messages'));else{const g=n('article',null,styles.stack);g.append(note('Директор'),n('div','Я ИИ-директор фабрики. Напишите задачу — разберу её, соберу команду под роли и модели и покажу ход работы здесь и во вкладке «Процесс».','font-size:14px;line-height:1.5'));feed.append(g);}}
 for(const m of L.messages){
 const owner=['owner','user'].includes(m.role),row=n('article',null,owner?'align-self:flex-end;max-width:80%;background:#13284A;border:1px solid #23406B;padding:12px 16px;border-radius:14px':styles.stack);
 row.className='chat-message';const meta=note((owner?'Вы':(m.agent_name||(m.role==='status'?'Фабрика':'Директор')))+(m.created_at?' · '+new Date(m.created_at).toLocaleString('ru-RU'):''));meta.className='message-meta';row.append(meta);
 const parts=!owner&&m.role!=='status'?splitDirectorResult(m.text):{result:m.text||'',verification:''};
 const body=n('div');body.className='director-result markdown-body';if(owner){body.style.whiteSpace='pre-wrap';body.textContent=parts.result;}else body.append(markdown(parts.result));row.append(body);
 if(parts.verification){const detail=n('details'),summary=n('summary','Как проверено ▸');detail.className='result-verification';summary.style.cursor='pointer';summary.style.listStyle='none';detail.append(summary);const content=n('div');content.className='markdown-body';content.append(markdown(parts.verification));detail.append(content);detail.ontoggle=()=>summary.textContent=detail.open?'Как проверено ▾':'Как проверено ▸';row.append(detail);}
 for(const a of arr(m.attachments)){if(!a.attachment_id)continue;const url='/api/chat/attachments/'+encodeURIComponent(a.attachment_id)+'/content',mime=a.mime_type||'';
 if(/^(image|video|audio)\//.test(mime)){const tag=mime.startsWith('image/')?'img':mime.startsWith('video/')?'video':'audio',media=n(tag);media.src=url;media.style.maxWidth='100%';media.style.borderRadius='12px';media.alt=a.name||'Вложение';if(tag==='img'){media.loading='lazy';media.onclick=()=>{const img=n('img');img.src=url;img.alt=media.alt;img.style.maxWidth='80vw';dialog(a.name||'Изображение',img);};}else media.controls=true;row.append(media);}
 row.append(safeLink(url,'↓ '+(a.name||'Скачать вложение'),a.name||'attachment'));}
 if(owner)feed.append(row);else{const wrap=n('div',null,'display:flex;gap:12px');wrap.className='agent-message';wrap.append(n('div',null,'flex:0 0 auto;width:30px;height:30px;border-radius:15px;background:linear-gradient(135deg,#2FE3EE,#8F66FF)'));row.style.minWidth='0';row.style.flexGrow='1';wrap.append(row);feed.append(wrap);}}
}
function renderDecisions(feed){
 const ids=new Set(here().map(t=>t.task_id));
 for(const d of L.decisions.filter(d=>d.status==='PENDING'&&ids.has(d.task_id))){
 const c=card('Нужно твоё решение');c.style.borderColor='#FFA838';c.append(n('div',d.question));
 const choices=n('div',null,styles.row);c.append(choices);for(const [label,s] of [['Да','APPROVED'],['Нет','REJECTED']])choices.append(action(label,async()=>{await request('/api/decisions/'+encodeURIComponent(d.decision_id)+'/decide',{status:s,decision_text:label});await refreshLive();},s==='APPROVED'?'success':'danger'));feed.append(c);}
}
function replaceButton(old,next){next.style.cssText=old.style.cssText;old.replaceWith(next);}
function taskBudgetLabel(job,finance){
 let payload=job?.payload;try{if(typeof payload==='string')payload=JSON.parse(payload);}catch{payload=null;}
 const amount=v=>v!==null&&v!==undefined&&v!==''&&Number.isFinite(Number(v))&&Number(v)>=0?Number(v):null;
 const limit=amount(job?.limit_usd??payload?.limit_usd),spent=amount(job?.cost_usd),ceiling=amount(finance?.director_spend?.approved_usd);
 const cv=convNow(),pr=arr(L.ws?.projects).find(p=>p.project_id&&p.project_id===cv?.project_id);
 if(limit===null&&pr?.budget_usd!=null)return 'Лимит проекта '+money(pr.budget_usd)+' · потрачено в проекте '+money(pr.spent_usd??0)+(spent!==null?' · это задание '+money(spent):'');
 return (limit!==null?'Лимит задания '+money(limit):'Без отдельного лимита, общий потолок '+(ceiling!==null?'$'+ceiling:'не получен'))+' · потрачено '+(spent!==null?money(spent):'$0');
}

function renderComposer(container){
 const textarea=container.querySelector('#msg');textarea.value=L.drafts[L.conv]||'';textarea.disabled=!L.conv;
 textarea.oninput=()=>L.drafts[L.conv]=textarea.value;textarea.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();sendLive();}};
 const attach=container.querySelector('[aria-label="Прикрепить файл"]');attach.onclick=()=>{const i=n('input');i.type='file';i.multiple=true;i.onchange=()=>uploadFiles(i.files);i.click();};
 container.ondragover=e=>e.preventDefault();container.ondrop=e=>{e.preventDefault();uploadFiles(e.dataTransfer.files);};
 textarea.onpaste=e=>{if(e.clipboardData.files.length){e.preventDefault();uploadFiles(e.clipboardData.files);}};
 const voice=container.querySelector('[aria-label="Голосовой ввод"]');voice.disabled=true;voice.title='Нет API распознавания речи';
 const send=container.querySelector('[aria-label="Отправить"]');{container.querySelector('.job-stop')?.remove();const run=projectJobs().find(active);if(run&&send){const st=button(L.stopping?.has(run.task_id)?'останавливается…':'■ Стоп',()=>stopJob(run));st.classList.add('job-stop');st.title='Остановить задание: фабрика закончит текущий вызов модели и больше не потратит денег';st.style.cssText='font-size:12px;padding:6px 10px;border-color:#FF5C6B;color:#FF8A95;margin-right:8px';st.disabled=!!L.stopping?.has(run.task_id)||uiReadOnly;send.before(st);}}if(send){send.onclick=sendLive;send.disabled=!L.conv||L.sending.has(L.conv);send.title=L.sending.has(L.conv)?'Отправляется':'Отправить';send.setAttribute('aria-busy',String(L.sending.has(L.conv)));if(L.sending.has(L.conv))send.textContent='•••';}
 for(const b of container.querySelectorAll('button')){
 const label=b.textContent.trim();
 if(label.startsWith('Директор:')){b.textContent='Директор: '+(L.selection?.director_model||'авто')+' ▾';replaceButton(b,action(b.textContent,()=>picker('director')));}
 else if(label.startsWith('Авто —'))replaceButton(b,action('Авто — подбирает директор',()=>saveSelection({executor_mode:'auto'})));
 else if(label.startsWith('Ручной —'))replaceButton(b,action('Ручной — ставлю сам',manualDialog));
 else if(label==='+ участник')b.replaceWith(missing(label,'Нет API выбора состава совета'));}
 for(const span of container.querySelectorAll('span'))if(span.textContent.startsWith('Лимит задания'))span.textContent=taskBudgetLabel(projectJobs().find(t=>t.task_id===L.job)||projectJobs()[0],L.finance);
 const council=Array.from(container.querySelectorAll('span')).find(x=>x.textContent==='Совет:')?.parentElement;if(council)council.replaceChildren(note('Состав совета определяет сервер. Результат — во вкладке «Судьи».'));
 const pending=n('div',null,styles.row);pending.id='pending-files';
 for(const item of L.uploads[L.conv]||[]){const c=n('span',item.name+(item.error?' — '+item.error:item.id?'':' — загружается'),styles.muted);c.append(button('×',()=>{L.uploads[L.conv]=L.uploads[L.conv].filter(x=>x!==item);renderLive();}));pending.append(c);}textarea.after(pending);
  const error=L.sendErrors[L.conv];if(error){const failure=n('div');failure.id='send-error';failure.className='send-error';failure.setAttribute('role','alert');
   const retry=button('не отправлено, повторить',sendLive);retry.disabled=uiReadOnly||L.sending.has(L.conv);retry.className='send-retry';failure.append(retry,n('span',error));textarea.setAttribute('aria-describedby','send-error');pending.after(failure);}

}
async function uploadFiles(files){
 if(uiReadOnly){L.notice='Просмотр без загрузки файлов';renderLive();return;}
 const cid=L.conv;if(!cid)return;const items=L.uploads[cid]||(L.uploads[cid]=[]);
 for(const file of [...files]){if(items.length>=16){L.notice='Не больше 16 файлов';break;}const item={name:file.name,id:null,error:null};items.push(item);renderLive();
 if(file.size>64*1024*1024){item.error='больше 64 МБ';continue;}
 try{const r=await request('/api/chat/uploads?name='+encodeURIComponent(file.name),file,{raw:true,headers:{'Content-Type':'application/octet-stream'}});item.id=r.upload_id;if(!item.id)throw new Error('Сервер не вернул файл');}catch(e){item.error=e.message;}}renderLive();
}
async function sendLive(){
 if(uiReadOnly)return;
 const cid=L.conv,draft=L.drafts[cid]||'',text=draft.trim(),items=L.uploads[cid]||[],to=component.state.council?'council':'director',owner=L.draftOwner;
 if(!cid||L.sending.has(cid)||(!text&&!items.length))return;
 if(items.some(x=>!x.id)){L.sendErrors[cid]='Дождитесь загрузки или удалите файлы с ошибками';renderLive();return;}
 const sentIds=new Set(items.map(x=>x.id));L.sending.add(cid);renderLive();let accepted=false;
 try{const response=await request('/api/chat/messages',{conversation_id:cid,text,uploads:items.map(x=>x.id),to});
  if(response?.ok===false||response?.error)throw new Error(response.error||'Сервер не принял сообщение');
  accepted=true;
  if(L.draftOwner===owner){if((L.drafts[cid]||'')===draft)L.drafts[cid]='';L.uploads[cid]=(L.uploads[cid]||[]).filter(x=>!sentIds.has(x.id));delete L.sendErrors[cid];L.notice='Сообщение передано серверу';}
 }catch(e){if(L.draftOwner===owner)L.sendErrors[cid]=e.message;}
 finally{L.sending.delete(cid);renderLive();}
 // A failed refresh must not turn an acknowledged send into a failed send.
 if(accepted&&L.auth&&L.draftOwner===owner){try{await refreshLive();}catch(e){L.notice='Сообщение отправлено. Не удалось обновить чат: '+e.message;renderLive();}}
}
async function saveSelection(patch,cid=L.conv){
 if(!L.selection||cid!==L.conv)throw new Error('Нет настроек выбора моделей');
 const current=L.selection,r=await request('/api/chat/model-selection',{conversation_id:cid,selection:{...current,...patch}});
 if(cid===L.conv){L.selection=r.selection;L.selectionResult={...L.selectionResult,selection:r.selection};L.notice='Выбор моделей сохранён';renderLive();}
}
function manualDialog(){
 if(!L.selection){unavailable('Ручной выбор');return;}
 const box=n('div',null,styles.stack),selects={};
 for(const [key,label] of [['executor_model','Исполнитель'],['reviewer_model','Независимый проверяющий']]){const wrap=n('label',label,styles.stack),s=n('select');s.setAttribute('aria-label',label);s.style.cssText=styles.input;s.append(n('option','Выберите модель'));s.options[0].value='';for(const m of L.candidates){const o=n('option',m.model_id);o.value=m.model_id;s.append(o);}s.value=L.selection[key]||'';selects[key]=s;wrap.append(s);box.append(wrap);}
 const cid=L.conv,d=dialog('Ручной режим',box);box.append(action('Сохранить',async()=>{const ex=selects.executor_model.value,rev=selects.reviewer_model.value;if(!ex||!rev)throw new Error('Выберите обе модели');await saveSelection({executor_mode:'manual',executor_model:ex,reviewer_model:rev},cid);d.close();},'primary'));
}
function picker(role){
 if(!L.selection){unavailable('Выбор модели');return;}
 const cid=L.conv,box=n('div',null,styles.stack),search=n('input');search.style.cssText=styles.input;search.placeholder='Найти модель';box.append(search);
 let filter='all',selected=role==='director'?[L.selection.director_model].filter(Boolean):[...(L.selection.role_models?.[role]||[])];
 const filters=n('div',null,styles.row),list=n('div',null,styles.stack+';max-height:380px;overflow:auto'),chosen=note('');
 for(const [id,title] of [['all','Все'],['new','Новинки'],['free','Бесплатные'],['strong','С оценкой']])filters.append(button(title,()=>{filter=id;draw();}));
 filters.append(missing('Подписки','Нет каталога подписочных моделей'));box.append(filters,list,chosen);
 function draw(){list.replaceChildren();let ms=L.candidates.filter(m=>m.model_id.toLowerCase().includes(search.value.toLowerCase()));
 if(filter==='free')ms=ms.filter(m=>m.pricing?.prompt!=null&&m.pricing?.completion!=null&&Number(m.pricing.prompt)===0&&Number(m.pricing.completion)===0);
 if(filter==='new')ms=ms.filter(m=>m.created).sort((a,b)=>b.created-a.created);
 if(filter==='strong')ms=ms.filter(m=>m.skills?.intelligence!=null).sort((a,b)=>b.skills.intelligence-a.skills.intelligence);
 for(const m of ms){const b=button((selected.includes(m.model_id)?'✓ ':'')+m.model_id,()=>{if(role==='director')selected=[m.model_id];else if(selected.includes(m.model_id))selected=selected.filter(x=>x!==m.model_id);else if(selected.length<3)selected.push(m.model_id);draw();});b.style.textAlign='left';b.title=m.pricing?.prompt!=null?'Вход '+money(Number(m.pricing.prompt)*1e6)+' / 1М':'Тариф: нет данных';list.append(b);}
 if(!ms.length)empty(list);chosen.textContent=selected.length?selected.join(' → '):'Подбирает директор';}
 search.oninput=draw;draw();const d=dialog(role==='director'?'Директор':'Модель: '+(L.roles[role]||role),box);
 async function persist(ids){const patch=role==='director'?{director_model:ids[0]||null}:{role_models:{...(L.selection.role_models||{}),[role]:ids}};await saveSelection(patch,cid);d.close();}
 box.append(action('Сохранить',()=>persist(selected),'primary'),action('Пусть подбирает директор',()=>persist([])));
}


function renderPanelLive(panel){
 const tab=component.state.tab||'team';
 if(tab==='map'){
  jobPicker(panel);{const run=projectJobs().find(t=>t.task_id===L.job&&active(t));if(run){const b=action(L.stopping?.has(run.task_id)?'Останавливается…':'■ Остановить задание',()=>stopJob(run));b.style.borderColor='#FF5C6B';b.style.color='#FF8A95';b.disabled=!!L.stopping?.has(run.task_id)||uiReadOnly;panel.append(b);}}const js=L.jobSteps,ban=n('div',null,'border:1px solid #1E4A6E;background:rgba(47,227,238,.06);border-radius:10px;padding:10px 12px;font-size:12px;line-height:1.5;color:#C3D2E3');
  ban.append(n('b','Оценка директора: ','color:#2FE3EE'),document.createTextNode(js?.summary||(projectJobs().length?'нет данных для этого задания':'появится, когда директор разберёт первое задание')));panel.append(ban);
  if(js)panel.append(note('Всего по заданию: '+money(js.cost_usd)+(js.director_tokens?.served_model?' · директор: '+js.director_tokens.served_model:'')));
  L.openSteps=L.openSteps||new Set();
  for(const t of selectedSteps()){const col=stepColor(t.status),open=L.openSteps.has(t.task_id)||t.status==='RUNNING',box=n('div',null,'border:1px solid '+(open?col:'#1E3350')+';border-radius:10px;background:#0E1A2E;overflow:hidden');
   const head=n('button',null,'all:unset;cursor:pointer;display:block;padding:9px 12px;width:calc(100% - 24px)');head.type='button';head.setAttribute('aria-expanded',String(open));
   const top=n('div',null,'display:flex;justify-content:space-between;gap:8px;align-items:baseline');top.append(n('span',(open?'▾ ':'▸ ')+(roleName(t.factory_role,t.agent_role)||t.step_id),'font-size:13px;font-weight:600;color:#E6EEF7'),n('span',status(t.status),'font-size:11px;font-weight:600;white-space:nowrap;color:'+col));
   head.append(top,n('div',(roleName(t.factory_role,t.agent_role)||'роль')+' · '+(t.served_model||t.model||'модель подбирается'),'font-size:11px;color:#8FA6C0;margin-top:3px'));
   head.onclick=()=>{if(L.openSteps.has(t.task_id))L.openSteps.delete(t.task_id);else L.openSteps.add(t.task_id);renderLive();};box.append(head);
   if(open){const body=n('div',null,'padding:0 12px 10px;display:grid;grid-template-columns:110px 1fr;gap:4px 10px;font-size:12px');
    const who={director:'директор',owner:'вы',auto:'авто',pin:'вы (закреплено)'}[t.selection_source]||t.selection_source||'нет данных';
    for(const [k,v] of [['Агент',t.agent_role],['Модель',t.served_model||t.model],['Кто выбрал',who],['Почему',t.reason],['Зависит от',arr(t.depends_on).join(', ')||'ни от кого'],['Расход',money(t.cost_usd)],['Вызовов',t.calls]])body.append(n('span',k,'color:#8FA6C0'),n('span',v??'нет данных','color:#E6EEF7'));
    box.append(body);const more=n('div',null,'padding:0 12px 10px');tokenRows(more,t);for(const f of arr(t.failures))more.append(note('Сбой: '+(f.model||'')+' — '+(f.reason||'нет данных')));more.append(action('Открыть шаг',()=>stepDialog(t)));box.append(more);}
   panel.append(box);}
  if(!selectedSteps().length&&projectJobs().length)empty(panel,errText('jobSteps'));
 }else if(tab==='team'){
  const limits=card('Подписки и лимиты');providerRows(limits);limits.append(action('Расходы фабрики',financeDialog));panel.append(limits);
  jobPicker(panel);
  const agents=arr(L.jobAgents?.agents),cnt=s=>agents.filter(a=>s.includes(a.status)).length;
  const swarm=n('div',null,'display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:4px');swarm.append(n('span','РОЙ · '+agents.length+' '+(agents.length===1?'АГЕНТ':agents.length>1&&agents.length<5?'АГЕНТА':'АГЕНТОВ'),'font-size:12px;font-weight:700;letter-spacing:.06em;color:#8FA6C0'));
  for(const [k,c,label] of [[['RUNNING'],'#FFA838','работают'],[['DONE','COMPLETED','IDLE'],'#3BEA8C','закончили'],[['WAITING'],'#8FA6C0','ждут']])swarm.append(n('span',cnt(k)+' '+label,'font-size:11px;border:1px solid '+c+';color:'+c+';border-radius:10px;padding:2px 8px'));
  panel.append(swarm,note('Режим «Авто»: модели ставит директор и пишет причину. Нажмите на модель — поставите свою.'));
  for(const a of agents){const col=stepColor(a.status),c=n('section',null,'border:1px solid #1E3350;border-radius:10px;background:#0E1A2E;padding:10px 12px;display:flex;flex-direction:column;gap:6px');c.dataset.agentId=a.agent_id;
   const top=n('div',null,'display:flex;align-items:center;gap:8px'),dot=n('span',null,'width:8px;height:8px;border-radius:4px;flex:none;background:'+col);if(a.status==='RUNNING')dot.className='live';
   const role=a.factory_role||'director',mb=button((a.served_model||a.model||'авто').split('/').pop()+' ▾',()=>picker(role));mb.style.cssText='margin-left:auto;font-size:11px;padding:3px 8px';mb.title='Сменить модель роли';
   top.append(dot,n('span',a.role==='director'?'Директор':(roleName(a.factory_role,a.role)||a.agent_id),'font-size:13px;font-weight:600;color:#E6EEF7'),n('span',status(a.status),'font-size:11px;color:'+col),mb);c.append(top);
   c.append(n('div','Задача: '+String(a.task||'нет данных').slice(0,140)+(String(a.task||'').length>140?'…':''),'font-size:12px;color:#C3D2E3'));
   if(a.context_used_pct!=null)c.append(meter('Контекст',a.context_used_pct,'#5B8CFF',(a.context_used_tokens??'?')+' / '+(a.context_length??'?')));
   const u=a.tokens;c.append(note('Токены: '+(u?(u.prompt_tokens??0)+' вх / '+(u.completion_tokens??0)+' вых':'нет данных')+' · '+(a.cost_usd!=null?money(a.cost_usd):'расход в общем счёте')+(a.limit_provider?' · '+a.limit_provider:'')));
   if(a.operation)c.append(note(a.operation));panel.append(c);}
  if(!agents.length&&projectJobs().length)empty(panel,errText('jobAgents'));
  const roles=n('details',null,'border:1px solid #1E3350;border-radius:10px;padding:8px 12px');roles.append(n('summary','Модели по ролям ('+Object.keys(L.roles).length+')','cursor:pointer;font-size:13px;font-weight:600'));
  for(const [role,title] of Object.entries(L.roles)){const r=n('div',null,'display:flex;justify-content:space-between;align-items:center;gap:8px;padding:5px 0;border-top:1px solid #16263D;font-size:12px'),models=L.selection?.role_models?.[role]||[];r.append(n('span',title),button(models.length?models.join(' → '):'подбирает директор',()=>picker(role)));roles.append(r);}
  panel.append(roles);
 }else if(tab==='judges')renderCouncil(panel);
 else if(tab==='log')renderProtocol(panel);
 else if(tab==='memory')renderMemory(panel);
 else if(tab==='graph'){const h=n('div',null,'display:flex;justify-content:space-between;gap:8px;align-items:baseline;flex-wrap:wrap');h.append(n('span','Граф знаний проекта · '+arr(L.graph?.nodes).length+' узлов · '+arr(L.graph?.edges).length+' связей','font-size:12px;color:#C3D2E3'),n('span','обновляется сам после каждого шага','font-size:11px;color:#3BEA8C'));panel.append(h,safeLink('brain.html?conversation_id='+encodeURIComponent(L.conv||''),'⤢ Открыть мозг проекта'));renderGraphLive(panel);
  const st=L.memory?.stopped;if(st&&(st.task||arr(st.done).length||arr(st.open).length)){const b=n('div',null,'border:1px solid #1E4A6E;background:rgba(47,227,238,.06);border-radius:10px;padding:10px 12px;font-size:12px;line-height:1.5;color:#C3D2E3');b.append(n('b','На чём остановились: ','color:#2FE3EE'),document.createTextNode([st.task,st.status?status(st.status):'',arr(st.done).length?'сделано: '+st.done.join(', '):'',arr(st.open).length?'дальше: '+st.open.join(', '):''].filter(Boolean).join('. ')));panel.append(b);}
  const recent=L.protocol.slice(-6).reverse();if(recent.length){const r=n('div',null,styles.stack);r.append(n('div','Последние изменения','font-size:12px;font-weight:600;color:#E6EEF7'));for(const e of recent){const row=n('div',null,'display:grid;grid-template-columns:42px 1fr;gap:8px;font-size:12px');const tm=e.at?new Date(e.at):null;row.append(n('span',tm&&!isNaN(tm)?tm.toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'}):'','color:#8FA6C0'),n('span',String(e.text||'').slice(0,160),'color:#C3D2E3'));r.append(row);}panel.append(r);}
 }
 else empty(panel);
}
async function stepDialog(t){
 const box=n('div',null,styles.stack),d=dialog(t.title||'Шаг',box);
 for(const [k,v] of [['Статус',status(t.status)],['Роль',roleName(t.factory_role,t.role)],['Модель',t.model],['Источник выбора',t.selection_source],['Почему',t.reason],['Стоимость',money(t.cost_usd)],['Вызовов',t.calls],['Зависит от',arr(t.depends_on).join(', ')]])box.append(note(k+': '+(v??'нет данных')));
 tokenRows(box,t);for(const f of arr(t.failures))box.append(note('Сбой: '+(f.reason||'нет данных')));
 const raw=n('details');raw.append(n('summary','Сведения сервера'),n('pre',JSON.stringify(t,null,2)));box.append(raw);
 box.append(action('Протокол',()=>{component.state.tab='log';d.close();renderLive();}),missing('Написать агенту','Чат принимает только director или council'));
}

function renderCouncil(panel){
 for(const s of L.council){const c=card(s.question||'Совет моделей');c.style.borderColor='#8F66FF';
 for(const m of arr(s.members)){const r=card(m.model||'Модель');r.append(note(m.error?'Ошибка ответа':m.position||'Нет данных'));
 if(!m.error){r.append(note(arr(m.reasons).join(' · ')));if(typeof m.confidence==='number')r.append(note('Уверенность '+Math.round(m.confidence*100)+'%'));}r.append(note(money(m.cost_usd)));c.append(r);}
 const j=s.judge||{};c.append(n('div',j.decision||'Решение судьи: нет данных'),note(j.why),note(j.dissent),note('Итого '+money(s.cost_usd)));panel.append(c);}
 if(!L.council.length)empty(panel,errText('council'));
}
function renderProtocol(panel){
 panel.dataset.protocolConversation=L.conv||'';
 panel.append(n('div','Протокол: '+titleConv(convNow()),styles.title));
 panel.append(note(L.protocol.length+' записей · '+new Set(L.protocol.map(e=>e.task_id).filter(Boolean)).size+' заданий'));
 if(L.errors.protocol){panel.append(note('Не удалось загрузить протокол: '+L.errors.protocol),action('Повторить загрузку протокола',refreshLive));return;}
 const row=n('div',null,styles.row),filter=n('input');filter.type='checkbox';const label=n('label','Только нарушения и сбои');label.prepend(filter);
 row.append(label,action('Выгрузить',async()=>{if(!L.conv)throw new Error('Выберите диалог');const b=await request('/api/protocol.md?conversation_id='+encodeURIComponent(L.conv),undefined,{blob:true}),u=URL.createObjectURL(b),a=n('a');a.href=u;a.download='protocol.md';a.click();setTimeout(()=>URL.revokeObjectURL(u),1000);}));panel.append(row);
 const list=n('div',null,styles.stack);panel.append(list);
 function draw(){list.replaceChildren();const records=L.protocol.filter(e=>!filter.checked||['bad','warn'].includes(e.level));
 for(const e of records.slice().reverse()){const c=card(e.task||'Протокол');c.style.borderLeft='3px solid '+(e.level==='bad'?'#FF5C6B':e.level==='warn'?'#FFA838':'#2FE3EE');c.append(note(e.at),n('div',e.text||''));list.append(c);}
 if(!records.length)empty(list,filter.checked?'Нарушений и сбоев нет':L.protocolFor!==L.conv?'Загрузка протокола…':'В этом диалоге пока нет записей протокола');}
 filter.onchange=draw;draw();
}
function renderMemory(panel){
 const m=L.memory;if(!m){if(L.errors.memory){panel.append(note('Не удалось загрузить память: '+L.errors.memory),action('Повторить',refreshLive));}return;}
 const present=v=>v!==null&&v!==undefined&&String(v).trim()!==''&&String(v).trim().toLocaleLowerCase()!=='нет данных';
 const s=m.stopped;
 {const f=card('Общая память фабрики');f.append(note('Владелец и предпочтения · действующие правила · инструкции ролей · каталог моделей и подписок · адреса всех проектов'),note('Записей: '+arr(m.factory).length));panel.append(f);
  const cvm=convNow(),prm=arr(L.ws?.projects).find(p=>p.project_id&&p.project_id===cvm?.project_id),g=card(prm?'Память проекта «'+prm.name+'»':'Память общего диалога'),grid=n('div',null,'display:grid;grid-template-columns:1fr 1fr;gap:4px 12px;font-size:12px;color:#C3D2E3'),kinds=k=>arr(L.graph?.nodes).filter(x=>x.kind===k).length;
  for(const [k,v] of [['Решения и правила',arr(m.facts).length],['Заметки шагов',arr(m.notes).length],['Файлы',kinds('file')],['Источники',kinds('source')],['Задания',projectJobs().length],['Открытые вопросы',arr(s?.open).length]])grid.append(n('span',k+' · '+v));g.append(grid);panel.append(g);
  const w=card('Что получает агент');w.append(note('Не всю историю, а нужную часть: цель шага, решения и правила проекта, свои входные файлы и короткую сводку. Новая модель на роли продолжает с того же места.'));panel.append(w);}
 if(s&&[s.task,s.status,...arr(s.done),...arr(s.open),s.spent_total_usd].some(present)){
  const stopped=card('На чём остановились');if(present(s.task))stopped.append(n('div',s.task,'font-size:13px;line-height:1.45'));if(present(s.status))stopped.append(note(status(s.status)));
  if(arr(s.done).filter(present).length)stopped.append(note('Сделано: '+s.done.filter(present).join(', ')));
  if(arr(s.open).filter(present).length)stopped.append(note('Осталось: '+s.open.filter(present).join(', ')));
  if(present(s.spent_total_usd))stopped.append(note('Расходы '+money(s.spent_total_usd)));panel.append(stopped);
 }
 for(const [key,title] of [['facts','Решения и правила'],['notes','Заметки шагов'],['factory','Общая память фабрики']]){
  const entries=arr(m[key]).filter(f=>f&&(present(f.fact)||present(f.title)));if(!entries.length)continue;
  const c=card(title);for(const f of entries){const item=n('details',null,'font-size:12px');item.append(n('summary',f.title||(f.fact||'').slice(0,100)||f.kind||'Запись','cursor:pointer'));if(present(f.fact))item.append(n('div',f.fact));if(present(f.at||f.by))item.append(note(f.at||f.by));c.append(item);}panel.append(c);
 }
 const add=card('Добавить в память проекта'),select=n('select');select.style.cssText=styles.input;
 for(const [v,title] of [['decision','Решение'],['constraint','Правило'],['issue','Проблема'],['next_step','Следующий шаг']]){const o=n('option',title);o.value=v;select.append(o);}
 const text=n('textarea');text.style.cssText=styles.input;text.placeholder='Факт для памяти проекта';const cid=L.conv;
 add.append(select,text,action('Записать',async()=>{if(!text.value.trim())throw new Error('Введите факт');await request('/api/project-memory',{conversation_id:cid,kind:select.value,fact:text.value.trim()});text.value='';await refreshLive();},'primary'));panel.append(add);
}
function financeDialog(){
 const c=n('div',null,styles.stack),f=L.finance;providerRows(c);
 if(f){c.append(note('Подтверждённые расходы runtime: '+money(f.actual_usd)),note('Месячный лимит: '+money(f.limit_usd)),note('Общий лимит фабрики — отдельно от баланса провайдера'));
 if(f.director_spend){const detail=n('details');detail.append(n('summary','Расходы директора — данные сервера'),n('pre',JSON.stringify(f.director_spend,null,2)));c.append(detail);}
 const [lw,limit]=field('Общий месячный лимит, $','number',f.limit_usd??''),[tw,threshold]=field('Порог предупреждения (0–1)','number',f.alert_threshold??'');limit.min='0';threshold.min='0';threshold.max='1';threshold.step='.01';c.append(lw,tw);
 c.append(action('Сохранить месячный лимит',async()=>{const v=Number(limit.value),t=Number(threshold.value);if(!limit.value||!threshold.value||!Number.isFinite(v)||v<0||!Number.isFinite(t)||t<0||t>1)throw new Error('Проверьте значения');await request('/api/finance/limits',{monthly_limit_usd:v,alert_threshold:t,source:'owner'});await refreshLive();d.close();},'primary'));
 }else empty(c,errText('finance'));const d=dialog('Подписки и лимиты',c);
}
function graphNodeInfo(node){
 const c=card(node.label||node.id);
 for(const k of ['kind','status','model','factory_role','cost_usd','created_at','updated_at','ref'])if(node[k]!=null)c.append(note(k+': '+node[k]));
 const edges=arr(L.graph?.edges).filter(e=>e.from===node.id||e.to===node.id);c.append(note('Связей: '+edges.length));
 for(const e of edges){const id=e.from===node.id?e.to:e.from,other=arr(L.graph?.nodes).find(x=>x.id===id);if(other)c.append(action(other.label||other.id,()=>dialog('Узел',graphNodeInfo(other))));}
 c.append(action('Протокол проекта',()=>{if(location.pathname.endsWith('brain.html'))component.state.view='log';else component.state.tab='log';document.querySelectorAll('dialog[open]').forEach(x=>x.close());renderLive();}));
 return c;
}
function renderGraphLive(panel){
 if(!L.graph){empty(panel,errText('graph'));return;}
 const controls=n('div',null,styles.row),q=n('input'),filter=n('select');q.placeholder='Найти узел…';q.value=L.search;q.style.cssText=styles.input;q.id='node-search';filter.style.cssText=styles.input;
 for(const [k,t] of [['all','Всё'],['project','Проекты'],['task','Задачи'],['step','Шаги'],['decision','Решения'],['file','Файлы'],['model','Модели']]){const o=n('option',t);o.value=k;filter.append(o);}filter.value=L.filter;
 const chips=n('div',null,styles.row);for(const [id,title] of [['all','всё'],['requirement','требования'],['decision','решения'],['file','файлы'],['source','источники'],['model','модели']]){const b=button(title,()=>{L.filter=id;draw();});b.dataset.filter=id;b.style.cssText='font-size:12px;border:1px solid #2B4670;border-radius:14px;padding:5px 10px;background:transparent;color:#C3D2E3';chips.append(b);}controls.append(chips,q,button('−',()=>{L.zoom=Math.max(.4,L.zoom-.2);draw();}),button('+',()=>{L.zoom=Math.min(3,L.zoom+.2);draw();}),button('Сброс',()=>{L.zoom=1;L.offset={x:0,y:0};draw();}));panel.append(controls);
 const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 1000 700');svg.style.cssText='width:100%;height:auto;min-height:320px;touch-action:none';svg.setAttribute('role','img');svg.setAttribute('aria-label','Граф знаний проекта');panel.append(svg);
 const info=card('Выбранный узел');info.id='selected-node';info.append(note('Нажмите на узел'));panel.append(info);
 const labelStatus=note('');labelStatus.className='graph-label-status';panel.append(labelStatus);const measure=document.createElement('canvas').getContext('2d');measure.font='13px Inter,system-ui';
 function sn(tag,attrs,text){const x=document.createElementNS(svg.namespaceURI,tag);for(const [k,v] of Object.entries(attrs))x.setAttribute(k,String(v));if(text!=null)x.textContent=String(text);return x;}
 function draw(){
 svg.replaceChildren();chips.querySelectorAll('button').forEach(b=>{b.style.borderColor=b.dataset.filter===L.filter?'#2FE3EE':'#2B4670';b.style.color=b.dataset.filter===L.filter?'#8AF4F9':'#C3D2E3';});const nodes=arr(L.graph.nodes).filter(x=>(L.filter==='all'||x.kind===L.filter)&&(x.label||x.id).toLowerCase().includes(L.search.toLowerCase())),hidden={};{const per={},cap=L.filter==='all'?14:40;for(let k=nodes.length-1;k>=0;k--){const x=nodes[k];if(x.kind==='project'||x.id===L.selected)continue;per[x.kind]=(per[x.kind]||0)+1;if(per[x.kind]>cap){hidden[x.kind]=(hidden[x.kind]||0)+1;nodes.splice(k,1);}}}const ids=new Set(nodes.map(x=>x.id));
 const defs=sn('defs',{}),grad=sn('radialGradient',{id:'live-core'});for(const [offset,color,opacity] of [['0%','#E8FEFF',1],['25%','#2FE3EE',.8],['100%','#0B1236',0]])grad.append(sn('stop',{'offset':offset,'stop-color':color,'stop-opacity':opacity}));defs.append(grad);svg.append(defs);
 const reference=document.getElementById('factory-template').content.querySelector('svg[aria-label="Мозг: граф знаний"]');if(reference)for(const dot of reference.querySelectorAll('circle'))if(Number(dot.getAttribute('r'))<=1.2)svg.append(dot.cloneNode(true));
 const group=sn('g',{transform:'translate('+(500+L.offset.x)+' '+(350+L.offset.y)+') scale('+L.zoom+') translate(-500 -350)'});svg.append(group);
 const positions=new Map(),center=nodes.find(x=>x.id==='project:'+L.graph.project_id)||nodes.find(x=>x.kind==='project')||nodes[0],others=nodes.filter(x=>x!==center);
 if(center)positions.set(center.id,[500,350]);
 const kinds=[...new Set(others.map(x=>x.kind))],kindName={project:'Проекты',task:'Задания',step:'Шаги',model:'Модели',file:'Файлы',decision:'Решения',requirement:'Требования',source:'Источники',error:'Ошибки',agent:'Агенты'};
 const anchors=new Map(kinds.map((k,i)=>{const a=i/Math.max(1,kinds.length)*Math.PI*2-Math.PI/2;return [k,[500+Math.cos(a)*215,350+Math.sin(a)*200,a]];}));
 for(const k of kinds){const ns=others.filter(x=>x.kind===k),[cx,cy,a]=anchors.get(k),spread=Math.min(Math.PI*.9,.42*ns.length);ns.forEach((v,i)=>{const t=ns.length===1?a:a-spread/2+spread*i/(ns.length-1),r=78+(i%2)*30;positions.set(v.id,[cx+Math.cos(t)*r,cy+Math.sin(t)*r]);});}
 const hubBoxes=[];
 for(const k of kinds){const [cx,cy]=anchors.get(k),col=palette[k]||'#8FA6C0';group.append(sn('line',{x1:500,y1:350,x2:cx,y2:cy,stroke:col,'stroke-opacity':'.55','stroke-width':'1.6'}));
  for(const v of others.filter(x=>x.kind===k)){const [x,y]=positions.get(v.id);group.append(sn('line',{x1:cx,y1:cy,x2:x,y2:y,stroke:col,'stroke-opacity':'.35','stroke-width':'1'}));}}
 const sel=L.selected&&ids.has(L.selected)?L.selected:null;
 if(sel)for(const e of arr(L.graph.edges)){if(!ids.has(e.from)||!ids.has(e.to)||(e.from!==sel&&e.to!==sel))continue;const a=positions.get(e.from),b=positions.get(e.to);group.append(sn('line',{x1:a[0],y1:a[1],x2:b[0],y2:b[1],stroke:'#FFFFFF','stroke-opacity':'.8','stroke-width':'1.6','stroke-dasharray':'4 4'}));}
 for(const k of kinds){const [cx,cy]=anchors.get(k),col=palette[k]||'#8FA6C0',cnt=others.filter(x=>x.kind===k).length+(hidden[k]||0),hg=sn('g',{role:'button',tabindex:'0','aria-label':(kindName[k]||k)+': '+cnt});hg.style.cursor='pointer';
  hg.append(sn('circle',{cx,cy,r:15,fill:'#0B1236',stroke:col,'stroke-width':2.2}),sn('text',{x:cx,y:cy+4,'text-anchor':'middle',fill:'#E6EEF7','font-size':11,'font-family':'Inter,system-ui'},cnt),sn('text',{x:cx,y:cy+33,'text-anchor':'middle',fill:'#E6EEF7','font-size':13,'font-weight':700,'font-family':'Inter,system-ui'},kindName[k]||k));if(hidden[k])hg.append(sn('text',{x:cx,y:cy+48,'text-anchor':'middle',fill:'#8FA6C0','font-size':11,'font-family':'Inter,system-ui'},'показаны свежие, ещё '+hidden[k]+' — фильтр или поиск'));
  hg.onclick=()=>{L.filter=L.filter===k?'all':k;draw();};group.append(hg);hubBoxes.push({x:cx-45,y:cy-18,w:90,h:56});}
 const occupied=[...hubBoxes],labelNodes=[...nodes].sort((a,b)=>(a.id===L.selected?-2:a===center?-1:0)-(b.id===L.selected?-2:b===center?-1:0));let labelled=0;
 function labelPosition(node,x,y){
  const chars=Array.from(node.label||node.id);let caption=chars.join('');while(caption.length&&measure.measureText(caption).width>210){chars.pop();caption=chars.join('')+'…';}
  const w=measure.measureText(caption).width+4,overlap=(a,b)=>a.x<b.x+b.w&&a.x+a.w>b.x&&a.y<b.y+b.h&&a.y+a.h>b.y;
  const blockers=nodes.filter(n=>n!==node).map(n=>{const [nx,ny]=positions.get(n.id),rad=n===center?25:10;return{x:nx-rad,y:ny-rad,w:rad*2,h:rad*2};});
  for(const gap of [15,35,60,90])for(const [lx,ly] of [[x+gap,y-12],[x-w-gap,y-12],[x-w/2,y-gap],[x-w/2,y+gap+14]]){
   const box={x:lx-4,y:ly-16,w:w+8,h:23};if(box.x<8||box.y<8||box.x+box.w>992||box.y+box.h>692)continue;
   if(occupied.some(b=>overlap(box,b))||blockers.some(b=>overlap(box,b)))continue;
   occupied.push(box);return {x:lx,y:ly,caption};
  }
  return null;
 }
 for(const node of labelNodes){const [x,y]=positions.get(node.id),g=sn('g',{role:'button',tabindex:'0','aria-label':node.label||node.id}),color=palette[node.kind]||'#8FA6C0';
 g.append(sn('circle',{cx:x,cy:y,r:12,fill:'transparent','pointer-events':'all'}));
 if(node===center)g.append(sn('circle',{cx:x,cy:y,r:90,fill:'url(#live-core)'}));g.append(sn('circle',{cx:x,cy:y,r:node===center?23:7,fill:color,stroke:L.selected===node.id?'white':color,'stroke-width':2}));
 const label=labelPosition(node,x,y);if(label){labelled++;g.append(sn('text',{x:label.x,y:label.y,fill:'#E6EEF7','font-size':13,'font-family':'Inter,system-ui','class':'graph-node-label'},label.caption));}g.append(sn('title',{},node.label||node.id));
 const choose=()=>{L.selected=node.id;draw();info.replaceChildren(graphNodeInfo(node));};g.onclick=choose;g.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();choose();}};group.append(g);}
 labelStatus.textContent='Подписей: '+labelled+' / '+nodes.length+'. Полное название — при наведении или выборе узла. Поиск показывает нужные узлы.';
 if(!nodes.length)svg.append(sn('text',{x:500,y:350,'text-anchor':'middle',fill:'#8FA6C0'},'Нет данных'));
 }
 q.oninput=()=>{L.search=q.value;draw();};filter.onchange=()=>{L.filter=filter.value;draw();};
 let drag=null;svg.onpointerdown=e=>{if(e.target.closest('[role="button"]'))return;drag={x:e.clientX,y:e.clientY,ox:L.offset.x,oy:L.offset.y};svg.setPointerCapture(e.pointerId);};svg.onpointermove=e=>{if(!drag)return;const scale=1000/svg.getBoundingClientRect().width;L.offset={x:drag.ox+(e.clientX-drag.x)*scale,y:drag.oy+(e.clientY-drag.y)*scale};draw();};svg.onpointerup=()=>drag=null;svg.onpointercancel=()=>drag=null;
 draw();
 panel.append(note(arr(L.graph.nodes).length+' узлов · '+arr(L.graph.edges).length+' связей'));
}

function renderBrainLive(root){
 const header=root.querySelector('header');
 for(const b of header.querySelectorAll('button'))if(b.textContent.startsWith('Проект «'))b.textContent='Проект «'+titleConv(convNow())+'»';
 const body=header.nextElementSibling,canvas=body.children[0],aside=body.querySelector('aside');canvas.replaceChildren();aside.replaceChildren();
 if(component.state.view==='memory')renderMemory(canvas);
 else if(component.state.view==='log')renderProtocol(canvas);
 else renderGraphLive(canvas);
 const selected=canvas.querySelector('#selected-node'),c=card('На чём остановились'),stopped=L.graph?.where_we_stopped;
 if(stopped){c.append(n('div',stopped.text,'font-size:13px;line-height:1.5;color:#E6EEF7'));if(arr(stopped.open).length)c.append(note('Дальше: '+stopped.open.join(' → ')));if(stopped.last_error)c.append(n('div','Последний сбой: '+stopped.last_error,'font-size:11px;color:#FF8A95'));}else empty(c,errText('graph'));aside.append(c);if(selected)aside.append(selected);
 const p=card('Последние изменения'),act={'node.created':'добавлен','edge.created':'связь','node.updated':'изменён','node.status':'статус'};
 for(const e of arr(L.graph?.recent_changes).filter(e=>e.label||e.action!=='edge.created').slice(0,8)){const row=n('div',null,'display:grid;grid-template-columns:40px 1fr;gap:8px;font-size:12px;cursor:pointer;padding:2px 0'),tm=e.at?new Date(e.at):null,col=palette[e.type]||'#8FA6C0';
  const txt=n('span',null,'color:#C3D2E3');txt.append(n('b',(act[e.action]||e.action||'')+' ','color:'+col+';font-weight:600'),document.createTextNode(e.label||e.type||'изменение'));
  row.append(n('span',tm&&!isNaN(tm)?tm.toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'}):'','color:#8FA6C0'),txt);row.onclick=()=>{const node=arr(L.graph?.nodes).find(x=>x.id===e.item);if(node){L.selected=node.id;renderLive();}};p.append(row);}
 if(!arr(L.graph?.recent_changes).length)empty(p,errText('graph'));aside.append(p);
 const counts=L.graph?.counts,running=arr(L.tasks).filter(t=>active(t)&&(L.graph?.scope==='factory'||t.conversation_id===L.conv)).length,tiles=n('div',null,'display:grid;grid-template-columns:1fr 1fr;gap:8px');
 for(const [v,label,col] of [[counts?.nodes??'—','узлов','#E6EEF7'],[counts?.edges??'—','связей','#E6EEF7'],[running,running?'заданий идёт':'заданий сейчас нет','#FFA838'],[counts?.by_type?.decision??0,'решений','#8F66FF']]){const t=n('div',null,'border:1px solid #1E3350;border-radius:10px;background:#0E1A2E;padding:10px 12px');t.append(n('div',String(v),'font-size:22px;font-weight:700;color:'+col),n('div',label,'font-size:11px;color:#8FA6C0'));tiles.append(t);}
 aside.append(tiles);if(counts?.truncated)aside.append(note('Показана часть узлов: '+arr(L.graph.nodes).length));
 const last=arr(L.graph?.recent_changes)[0]?.at,lt=last?new Date(last):null;header.lastElementChild.textContent=(L.online?'обновляется сам после каждого шага':'нет связи с фабрикой')+(lt&&!isNaN(lt)?' · последнее '+lt.toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'}):'');header.lastElementChild.style.color=L.online?'#3BEA8C':'#FF8A95';
 if(!canvas.querySelector('.graph-legend')&&component.state.view!=='memory'&&component.state.view!=='log'){const lg=n('div',null,'display:flex;gap:14px;flex-wrap:wrap;font-size:11px;color:#8FA6C0;margin-top:6px');lg.className='graph-legend';for(const [k,t] of [['requirement','требование'],['decision','решение'],['file','файл'],['step','шаг'],['model','модель'],['error','ошибка']]){const it=n('span');it.append(n('span',null,'display:inline-block;width:8px;height:8px;border-radius:4px;margin-right:5px;background:'+palette[k]),document.createTextNode(t));lg.append(it);}canvas.append(lg);}
}


/* E2: current server projections. Native EventSource owns Last-Event-ID. */
function graphAdapter(data){
 if(!data)return null;
 return {...data,nodes:arr(data.nodes).map(x=>({...x,kind:x.type,model:x.props?.model,factory_role:x.props?.factory_role,cost_usd:x.props?.cost_usd})),
 edges:arr(data.edges).map(x=>({...x,from:x.src,to:x.dst,kind:x.type}))};
}
function projectJobs(){
 return arr(L.tasks).filter(t=>t.conversation_id===L.conv&&!t.parent_task_id&&(t.source==='director-circuit'||String(t.task_id).startsWith('director-msg-')))
 .sort((a,b)=>String(b.updated_at||'').localeCompare(String(a.updated_at||'')));
}
function selectedSteps(){
 return arr(L.jobSteps?.steps).map(s=>({...s,task_id:L.job+':'+s.step_id,parent_task_id:L.job,conversation_id:L.conv,
 title:s.instruction||s.role||s.step_id,agent_role:s.role,selection_reason:s.reason}));
}
function jobPicker(parent){
 const jobs=projectJobs();if(!jobs.length){empty(parent,'Нет данных о заданиях этого диалога');return;}
 const label=n('label','Задание',styles.stack),select=n('select');select.style.cssText=styles.input;select.setAttribute('aria-label','Задание');
 for(const job of jobs){const o=n('option',(job.title||job.task_id)+' · '+status(job.status));o.value=job.task_id;select.append(o);}
 select.value=L.job||'';select.onchange=()=>{L.job=select.value;L.jobSteps=null;L.jobAgents=null;renderLive();refreshLive();};label.append(select);parent.append(label);
}
function providerRows(parent){
 const providers=arr(L.providers?.providers);
 if(!providers.length){empty(parent,errText('providers'));return;}
 for(const p of providers){
 const on=!/не подключ/i.test(p.status||''),c=n('div',null,'border:1px solid #1E3350;border-radius:8px;padding:7px 10px;background:#0B1628;display:flex;flex-direction:column;gap:4px'+(on?'':';opacity:.55'));c.dataset.provider=p.provider;
 const top=n('div',null,'display:flex;justify-content:space-between;gap:8px;font-size:12px');top.append(n('span',p.provider+(on?'':' · не подключено'),'font-weight:600;color:#E6EEF7'));
 const acc=p.accuracy||(p.remaining_usd!=null?'точно':p.remaining_estimate!=null?'оценка':'');if(acc)top.append(n('span',acc,'font-size:10px;color:'+(acc==='точно'?'#3BEA8C':'#FFA838')));c.append(top);
 const line=p.remaining_usd!=null?'Остаток '+money(p.remaining_usd):p.remaining_estimate!=null?'осталось ≈ '+p.remaining_estimate+' из '+(p.daily_limit??'?')+' запросов в день':'';
 if(line)c.append(n('div',line+(p.level&&p.level!=='норма'?' · '+p.level:''),'font-size:11px;color:#C3D2E3'));
 const pct=p.remaining_pct!=null?Number(p.remaining_pct):(p.remaining_estimate!=null&&p.daily_limit?100*p.remaining_estimate/p.daily_limit:null);
 if(pct!=null&&Number.isFinite(pct))c.append(meter('',pct,pct<25?'#FF5C6B':pct<50?'#FFA838':'#3BEA8C',Math.round(pct)+'%'));
 const tip=[p.checked_at?'Проверено '+new Date(p.checked_at).toLocaleString('ru-RU'):'',p.requests_today!=null?'запросов за сутки: '+p.requests_today:'',p.note||'',p.error?'Ошибка: '+p.error:''].filter(Boolean).join(' · ');if(tip)c.title=tip;if(p.error)c.append(note('Ошибка: '+p.error));parent.append(c);
 }
}
function stopJob(job){const box=n('div',null,styles.stack);box.append(n('div','«'+String(job.title||job.task_id).slice(0,120)+'»'),note('Фабрика закончит текущий вызов модели и дальше по этому заданию ничего не потратит. Сделанное сохранится.'),action('Да, остановить',async()=>{await request('/api/jobs/'+encodeURIComponent(job.task_id)+'/stop',{});L.stopping=L.stopping||new Set();L.stopping.add(job.task_id);L.notice='Задание останавливается — после текущего вызова модели';d.close();renderLive();refreshLive();},'primary'));const d=dialog('Остановить задание?',box);}
function plural(n,one,few,many){const a=Math.abs(n)%100,b=a%10;return n+' '+(a>10&&a<20?many:b===1?one:b>1&&b<5?few:many);}
const ROLE_RU={architect:'Архитектор',designer:'Дизайнер',developer:'Разработчик',tester:'Тестировщик',reviewer:'Ревьюер',acceptor:'Приёмщик',editor:'Монтажёр',researcher:'Исследователь',writer:'Автор текстов',director:'Директор',result_reviewer:'Проверка результата',plan_reviewer:'Проверка плана',artist:'Художник',analyst:'Аналитик'};
function roleName(key,fallback){return L.roles?.[key]||ROLE_RU[key]||ROLE_RU[fallback]||fallback||key||'';}
function stepColor(s){return ['DONE','COMPLETED','IDLE'].includes(s)?'#3BEA8C':s==='RUNNING'?'#FFA838':['FAILED','BLOCKED'].includes(s)?'#FF5C6B':'#8FA6C0';}
function meter(label,pct,color,text){const r=n('div',null,'display:grid;grid-template-columns:'+(label?'70px ':'')+'1fr auto;gap:8px;align-items:center;font-size:11px;color:#8FA6C0'),t=n('div',null,'height:5px;border-radius:3px;background:#1A2B44;overflow:hidden'),v=Math.max(0,Math.min(100,Number(pct)||0));t.append(n('div',null,'height:100%;width:'+Math.max(v,1)+'%;background:'+color));if(label)r.append(n('span',label));r.append(t,n('span',text||v+'%'));return r;}
function tokenRows(parent,item){
 const u=item.tokens;
 parent.append(note(u?'Токены: вход '+(u.prompt_tokens??'нет данных')+' · выход '+(u.completion_tokens??'нет данных')+' · рассуждение '+(u.reasoning_tokens??'нет данных'):'Токены: нет данных'));
 if(item.context_used_pct!=null&&Number.isFinite(Number(item.context_used_pct))){const bar=n('progress');bar.max=100;bar.value=Math.max(0,Math.min(100,item.context_used_pct));bar.setAttribute('aria-label','Контекст агента');parent.append(bar,note('Контекст последнего вызова: '+item.context_used_pct+'% · '+(item.context_used_tokens??'?')+' / '+(item.context_length??'?')));}
 else parent.append(note('Контекст: нет данных'));
 if(item.served_model&&item.served_model!==item.model)parent.append(note('Фактически ответила: '+item.served_model));
}
function readOnlyControls(root){
 if(!uiReadOnly)return;
 const deny=new Set(['В архив','Вернуть из архива','+ Новый проект','Создать','Записать','Да','Нет','Выйти','Сохранить','Сохранить месячный лимит','Пусть подбирает директор','Авто — подбирает директор']);
 for(const b of root.querySelectorAll('button')){
 if(deny.has(b.textContent.trim())||['Отправить','Прикрепить файл'].includes(b.getAttribute('aria-label'))){b.disabled=true;b.title='Просмотр без изменений';}
 }
 for(const a of root.querySelectorAll('a[href]')){try{const u=new URL(a.href,location.href);if(u.origin===location.origin&&/\/(app|brain)\.html$/.test(u.pathname)){u.searchParams.set('readonly','1');a.href=u.href;}}catch{}}
}

window.addEventListener('pageshow',e=>{if(e.persisted&&!uiPreview)startLive();});
window.addEventListener('pagehide',()=>{stopStream();clearInterval(L.pollTimer);});

component=new Component({});
window.factoryUI={component,render};
if(uiPreview)render();else startLive();
