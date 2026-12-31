const search=document.querySelector('#find'),ids=document.querySelector('#channels'),results=document.querySelector('#results');
const originalChannels={{cfg.channels|tojson}},removal=document.querySelector('#removal-options'),clean=removal.querySelector('input');
const sourceSelect=document.querySelector('#silo-source'),manual=document.querySelector('#manual-channels'),
 playlistStatus=document.querySelector('#playlist-status'),summary=document.querySelector('#silo-summary');
const savedSource={{cfg.get('silo_source','')|tojson}},lastSource={{report.get('silo_source','')|tojson}},
 lastEnabled=new Set({{report.get('request_channels',[])|tojson}});
function showChannels(){
 const follow=!!sourceSelect.value;
 manual.classList.toggle('following',follow);
 summary.hidden=!follow;

 const current=sourceSelect.value===savedSource && savedSource===lastSource;
 for(const row of manual.children){
  const input=row.querySelector('input');
  const eligible=follow?current&&lastEnabled.has(input.value):input.checked;
  row.querySelector('small').textContent=eligible?'Eligible':follow&&!current?'Pending':'Preview';
 }
 summary.textContent=current?'Based on the last guide refresh.':'Save to check enabled channels on the next guide refresh.';
}
manual.onchange=sourceSelect.onchange=showChannels;
{% if configured('silo') %}
(async()=>{
 try{
  const response=await fetch('./silo-playlists.json');
  if(!response.ok)throw Error();
  const {items}=await response.json();
  for(const item of items){
   const option=item.id===savedSource?sourceSelect.options[1]:new Option();
   option.textContent='Silo · '+item.name+(item.enabled?'':' (disabled)');
   option.value=item.id;
   option.disabled=!item.enabled && item.id!==savedSource;
   if(item.id!==savedSource)sourceSelect.add(option);
  }
  playlistStatus.textContent=items.length?'Choose a Silo playlist to follow its enabled channels at each guide refresh. Keep new channels disabled in Silo to preview them first.':'No Silo playlists found.';
 }catch{playlistStatus.textContent='Unable to read Silo playlists. Check that the Silo key has TV administrator access.'}
})();
{% endif %}
function checkRemoval(){
 const selected=new Set(ids.value.split(',').map(id=>id.trim()).filter(Boolean));
 const checked=new Set([...manual.querySelectorAll('input:checked')].map(input=>input.value));
 manual.replaceChildren();
 for(const id of selected){
  const row=document.createElement('div'),label=document.createElement('label'),input=document.createElement('input');
  label.className='remove-unused';
  input.type='checkbox';input.name='request_channel';input.value=id;input.checked=checked.has(id);
  input.setAttribute('aria-label','Allow automatic requests for '+id);
  label.append(input,id);
  const remove=document.createElement('button');
  remove.type='button';remove.textContent='Remove';
  remove.setAttribute('aria-label','Remove '+id);
  remove.onclick=event=>{
   event.preventDefault();
   ids.value=ids.value.split(',').map(s=>s.trim()).filter(s=>s!==id).join(', ');
   checkRemoval();search.oninput();
  };
  row.append(label,document.createElement('small'),remove);
  manual.append(row);
 }
 showChannels();
 const removed=originalChannels.filter(id=>!selected.has(id));
 const scope=JSON.stringify(removed);
 if(removal.dataset.scope!==scope)clean.checked=false;
 removal.dataset.scope=scope;
 removal.hidden=clean.disabled=!removed.length;
}
ids.addEventListener('input',()=>{checkRemoval();search.oninput()});
ids.form.addEventListener('submit',event=>{
 if(!ids.value.split(',').some(id=>id.trim())){
  event.preventDefault();search.focus();notifyUser('Select at least one guide channel.');
 }
});
checkRemoval();
let catalog;
search.oninput=async()=>{
 try{
 catalog??=Object.entries(await (await fetch('./catalog.json')).json());
 const term=search.value.trim().toLowerCase();
 results.replaceChildren();
 if(!term)return;
 for(const [id,name] of catalog.filter(pair=>pair.join(' ').toLowerCase().includes(term)).slice(0,12)){
 const btn=document.createElement('button');btn.type='button';
 const selected=new Set(ids.value.split(',').map(x=>x.trim()).filter(Boolean));
 btn.textContent=(selected.has(id)?'Remove ':'Add ')+name+' · '+id;
 btn.onclick=()=>{if(selected.has(id))selected.delete(id);else selected.add(id);ids.value=[...selected].join(', ');checkRemoval();search.oninput()};
 results.append(btn,' ');
 }
 if(!results.children.length)results.textContent='No channels found';
 }catch{results.textContent='Channel list unavailable'}
};
