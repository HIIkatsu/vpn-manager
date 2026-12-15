(() => {
"use strict";
const $ = id => document.getElementById(id);
const csrf = document.querySelector('meta[name="admin-csrf"]')?.content;
let toastTimer, detail=null, drawerTrigger=null, detailAbort=null, pendingForm=null, campaignData=null;
const selected=new Set();
function toast(message){$("toast").textContent=message;$("toast").hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$("toast").hidden=true,4500);}
function restoreTheme(){let theme;try{theme=localStorage.getItem("admin-theme");}catch{}document.documentElement.dataset.theme=theme || (matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light");}
restoreTheme();
$("theme-toggle")?.addEventListener("click",()=>{const theme=document.documentElement.dataset.theme==="dark"?"light":"dark";document.documentElement.dataset.theme=theme;try{localStorage.setItem("admin-theme",theme);}catch{}renderChart(currentChart);});
$("refresh")?.addEventListener("click",()=>location.reload());
document.querySelectorAll("[data-auto-submit]").forEach(el=>el.addEventListener("change",()=>el.form.requestSubmit()));
$("menu-toggle")?.addEventListener("click",()=>{const open=$("sidebar").classList.toggle("open");$("mobile-overlay").classList.toggle("open",open);$("menu-toggle").setAttribute("aria-expanded",String(open));});
$("mobile-overlay")?.addEventListener("click",()=>{$("sidebar").classList.remove("open");$("mobile-overlay").classList.remove("open");$("menu-toggle").setAttribute("aria-expanded","false");});
document.addEventListener("keydown",e=>{if(e.key==="Escape" && $("sidebar")?.classList.contains("open")){ $("mobile-overlay").click();$("menu-toggle").focus();}});
function openDialog(id){$(id).showModal();}
document.querySelectorAll("[data-dialog]").forEach(b=>b.addEventListener("click",()=>openDialog(b.dataset.dialog)));
document.querySelectorAll("[data-close]").forEach(b=>b.addEventListener("click",()=>b.closest("dialog").close()));
async function api(url,payload){const r=await fetch(url,{method:"POST",headers:{"Content-Type":"application/json","X-Admin-CSRF":csrf},body:JSON.stringify(payload)});const d=await r.json().catch(()=>({detail:"Не удалось прочитать ответ сервера."}));if(!r.ok)throw new Error(typeof d.detail==="string"?d.detail:"Проверьте заполненные поля.");return d;}
async function submitForm(form){
 if(form.dataset.busy)return;
 form.dataset.busy="true";const buttons=[...form.querySelectorAll("button")];buttons.forEach(b=>b.disabled=true);
 try{const r=await fetch(form.action,{method:"POST",body:new FormData(form)});if(!r.ok){const d=await r.json().catch(()=>({detail:"Не удалось выполнить действие."}));throw new Error(typeof d.detail==="string"?d.detail:"Проверьте данные формы.");}try{sessionStorage.setItem("admin-toast","Изменения сохранены. Действия с подключениями проверьте в очереди.");}catch{}location.reload();}
 catch(e){toast(e.message||"Нет связи с сервером. Проверьте результат перед повтором.");delete form.dataset.busy;buttons.forEach(b=>b.disabled=false);}
}
document.addEventListener("submit",e=>{
 const f=e.target;if(f.id==="campaign-form")return;
 if(f.method.toLowerCase()!=="post")return;
 e.preventDefault();if(f.dataset.busy)return;
 if(f.dataset.confirm){pendingForm=f;$("confirm-text").textContent=f.dataset.confirm;openDialog("confirm-dialog");}
 else submitForm(f);
});
$("confirm-submit")?.addEventListener("click",()=>{const form=pendingForm;pendingForm=null;$("confirm-dialog").close();if(form)submitForm(form);});
$("confirm-dialog")?.addEventListener("close",()=>pendingForm=null);
function closeDrawer(){detailAbort?.abort();$("user-drawer").classList.remove("open");$("drawer-overlay").hidden=true;document.body.classList.remove("locked");drawerTrigger?.focus();detail=null;}
$("drawer-close")?.addEventListener("click",closeDrawer);
$("drawer-overlay")?.addEventListener("click",closeDrawer);
document.addEventListener("keydown",e=>{
 if(!$("user-drawer").classList.contains("open")||document.querySelector("dialog[open]"))return;
 if(e.key==="Escape"){closeDrawer();return;}
 if(e.key==="Tab"){const els=[...$("user-drawer").querySelectorAll('button:not(:disabled),input:not([type=hidden]):not(:disabled),a[href]')].filter(el=>el.getClientRects().length);const first=els[0],last=els.at(-1);if(e.shiftKey&&document.activeElement===first){e.preventDefault();last?.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first?.focus();}}
});
async function openUser(id,trigger){
 drawerTrigger=trigger;detail=null;detailAbort?.abort();detailAbort=new AbortController();
 $("user-drawer").classList.add("open");$("drawer-overlay").hidden=false;document.body.classList.add("locked");$("drawer-loading").hidden=false;$("drawer-content").hidden=true;$("drawer-error").hidden=true;$("drawer-close").focus();
 try{const r=await fetch("/admin/users/"+encodeURIComponent(id),{signal:detailAbort.signal});if(!r.ok)throw new Error(r.status===404?"Пользователь не найден.":"Не удалось загрузить пользователя.");detail=await r.json();$("drawer-title").textContent=detail.username?"@"+detail.username:"Пользователь "+detail.telegram_id;
 const values={id:detail.telegram_id,state:detail.status,end:detail.end,traffic:detail.traffic,created:detail.created,os:detail.os,paid:detail.paid_total};
 Object.entries(values).forEach(([key,val])=>$("detail-"+key).textContent=String(val ?? "—"));
 $("detail-state").className="badge "+detail.state;
 $("user-drawer").querySelectorAll('[name="user_id"]').forEach(el=>el.value=detail.id);
 $("toggle-access").textContent=detail.enabled?"Приостановить":"Включить доступ";$("detail-date").value=detail.end_input;
 const unlimited=detail.end_input==="";$("extend-user").disabled=unlimited;$("unlimited-hint").hidden=!unlimited;
 $("detail-payments").replaceChildren();
 if(!detail.payments.length){const p=document.createElement("p");p.className="muted";p.textContent="Платежей пока нет.";$("detail-payments").append(p);}
 for(const pay of detail.payments){const row=document.createElement("div");row.className="detail-pair";const date=document.createElement("span");date.textContent=pay.date;const amount=document.createElement("span");amount.textContent=pay.amount+" · "+({succeeded:"Оплачен",pending:"Ожидает",canceled:"Отменён"}[pay.status]||pay.status);row.append(date,amount);$("detail-payments").append(row);}
 $("drawer-loading").hidden=true;$("drawer-content").hidden=false;
 }catch(e){if(e.name==="AbortError")return;$("drawer-loading").hidden=true;$("drawer-error").textContent=e.message||"Нет связи с сервером.";$("drawer-error").hidden=false;}
}
document.querySelectorAll("[data-user]").forEach(b=>b.addEventListener("click",()=>openUser(b.dataset.user,b)));
async function copy(value){if(!value)return;try{await navigator.clipboard.writeText(value);toast("Скопировано.");}catch{toast("Не удалось скопировать. Проверьте разрешение на буфер обмена.");}}
$("copy-sub")?.addEventListener("click",()=>copy(detail?.subscription_url));
$("copy-key")?.addEventListener("click",()=>copy(detail?.uuid));
function updateSelection(){const boxes=[...document.querySelectorAll(".user-select")];$("selection-bar")&&($("selection-bar").hidden=!selected.size);$("selected-count")&&($("selected-count").textContent=selected.size);if($("select-page")){$("select-page").checked=boxes.length>0&&boxes.every(b=>b.checked);$("select-page").indeterminate=boxes.some(b=>b.checked)&&!boxes.every(b=>b.checked);}}
document.querySelectorAll(".user-select").forEach(b=>b.addEventListener("change",()=>{b.checked?selected.add(Number(b.value)):selected.delete(Number(b.value));updateSelection();}));
$("select-page")?.addEventListener("change",e=>{document.querySelectorAll(".user-select").forEach(b=>{b.checked=e.target.checked;b.checked?selected.add(Number(b.value)):selected.delete(Number(b.value));});updateSelection();});
$("clear-selection")?.addEventListener("click",()=>{selected.clear();document.querySelectorAll(".user-select").forEach(b=>b.checked=false);updateSelection();});
function openCampaign(audience){campaignData=null;$("campaign-form").reset();$("campaign-audience").value=audience;$("campaign-form").hidden=false;$("campaign-review").hidden=true;$("campaign-error").textContent="";$("campaign-commit").disabled=false;openDialog("campaign-dialog");}
document.querySelectorAll("[data-campaign]").forEach(b=>b.addEventListener("click",()=>openCampaign(b.dataset.campaign)));
$("campaign-form")?.addEventListener("submit",async e=>{
 e.preventDefault();const form=e.target,button=$("campaign-preview");if(button.disabled)return;button.disabled=true;$("campaign-error").textContent="";
 const fd=new FormData(form);const input={audience:fd.get("audience"),days:Number(fd.get("days")),message:String(fd.get("message")||""),selected:[...selected]};
 try{const preview=await api("/admin/campaign/preview",input);campaignData={...input,campaign_id:preview.campaign_id,effective_at:preview.effective_at,signature:preview.signature,message:preview.message};
 $("campaign-summary").textContent="Получателей: "+preview.count+". Подписок будет продлено: "+preview.extended+".";
 $("campaign-message").textContent=preview.message;$("campaign-message").hidden=!preview.message;
 $("campaign-warning").textContent="Безлимит сохранится у "+preview.unlimited_preserved+" пользователей."+ (preview.reactivated?" Доступ будет возобновлён у "+preview.reactivated+" пользователей.":"")+" Предпросмотр действует 10 минут.";
 $("campaign-recipients").replaceChildren();for(const person of preview.recipients){const row=document.createElement("div");row.className="preview-person";const name=document.createElement("span");name.textContent=person.username?"@"+person.username+" · "+person.telegram_id:String(person.telegram_id);const effect=document.createElement("span");effect.className="muted";effect.textContent=person.extend?"До "+new Date(person.after).toLocaleString("ru-RU",{timeZone:"Europe/Moscow",dateStyle:"short",timeStyle:"short"}):person.before===null?"Безлимит сохраняется":"Без изменения срока";row.append(name,effect);$("campaign-recipients").append(row);}
 $("campaign-form").hidden=true;$("campaign-review").hidden=false;$("campaign-commit").textContent=preview.message&&preview.days?"Продлить и отправить":preview.message?"Отправить сообщения":"Начислить дни";$("campaign-commit").focus();
 }catch(e){$("campaign-error").textContent=e.message||"Не удалось проверить получателей.";}finally{button.disabled=false;}
});
$("campaign-back")?.addEventListener("click",()=>{$("campaign-form").hidden=false;$("campaign-review").hidden=true;$("campaign-error").textContent="";campaignData=null;});
$("campaign-commit")?.addEventListener("click",async()=>{
 if(!campaignData||$("campaign-commit").disabled)return;$("campaign-commit").disabled=true;$("campaign-error").textContent="";
 try{const result=await api("/admin/campaign/commit",campaignData);try{sessionStorage.setItem("admin-toast","Продлено: "+result.extended+". Сообщений в очереди: "+result.messages+".");}catch{}location.href="/admin?section=operations";}
 catch(e){$("campaign-error").textContent=e.message||"Результат не подтверждён. Повтор этой же операции не начислит дни дважды.";$("campaign-commit").disabled=false;}
});
function filterPayments(){const query=($("payment-search")?.value||"").trim().toLowerCase().replace(/^@/,"");const state=$("payment-state")?.value||"all";let visible=0;document.querySelectorAll("[data-payment-query]").forEach(row=>{const show=(!query||row.dataset.paymentQuery.toLowerCase().includes(query))&&(state==="all"||row.dataset.paymentState===state);row.hidden=!show;if(show)visible++;});if($("payment-count"))$("payment-count").textContent=visible+" платежей";if($("payment-empty"))$("payment-empty").hidden=visible>0;}
$("payment-search")?.addEventListener("input",filterPayments);$("payment-state")?.addEventListener("change",filterPayments);
const data=JSON.parse($("chart-data")?.textContent||"[]");let currentChart="revenue";
function bytes(n){let i=0;const units=["Б","КБ","МБ","ГБ","ТБ"];while(n>=1024&&i<4){n/=1024;i++;}return new Intl.NumberFormat("ru-RU",{maximumFractionDigits:1}).format(n)+" "+units[i];}
function svg(tag,attrs,txt){const el=document.createElementNS("http://www.w3.org/2000/svg",tag);Object.entries(attrs).forEach(([k,v])=>el.setAttribute(k,v));if(txt!==undefined)el.textContent=txt;return el;}
function renderChart(type){
 const chart=$("main-chart");if(!chart)return;currentChart=type;chart.replaceChildren();const values=data.map(d=>d[type]);const known=values.filter(v=>v!==null&&v!==undefined);const sum=known.reduce((s,v)=>s+Number(v),0);const max=Math.max(1,...known);const format=v=>type==="revenue"?new Intl.NumberFormat("ru-RU",{maximumFractionDigits:0}).format(v)+" ₽":type==="traffic"?bytes(v):String(v);
 $("chart-value").textContent=known.length?format(sum):"История ещё собирается";
 $("chart-hint").textContent=type==="traffic"?"Суточный трафик собирается с момента обновления админки. Дни без истории не считаются нулевыми.":type==="registrations"?"Новые пользователи по дате регистрации, московское время.":"Только успешные платежи, по дате их создания. Московское время.";
 chart.setAttribute("aria-label",({revenue:"Выручка",registrations:"Регистрации",traffic:"Трафик"}[type])+" по дням. Итого: "+(known.length?format(sum):"нет данных"));
 const left=54,right=626,top=15,bottom=185,width=right-left,height=bottom-top;
 for(let i=0;i<4;i++){const y=top+i*height/3;chart.append(svg("line",{x1:left,x2:right,y1:y,y2:y,stroke:"var(--line)","stroke-width":1}));chart.append(svg("text",{x:left-10,y:y+4,"text-anchor":"end"},format(max*(1-i/3))));}
 const step=width/Math.max(1,data.length-1);let segment=[];
 function drawSegment(){if(!segment.length)return;const line=segment.map((p,i)=>(i?"L":"M")+p.x+","+p.y).join(" ");if(segment.length>1)chart.append(svg("path",{d:line+" L"+segment.at(-1).x+","+bottom+" L"+segment[0].x+","+bottom+" Z",fill:"var(--accent-soft)",opacity:.7}));chart.append(svg("path",{d:line,fill:"none",stroke:"var(--accent)","stroke-width":2.3,"stroke-linejoin":"round"}));for(const p of segment){const circle=svg("circle",{cx:p.x,cy:p.y,r:segment.length<8?3:2,fill:"var(--accent)"});circle.append(svg("title",{},p.label+": "+format(p.value)));chart.append(circle);}segment=[];}
 values.forEach((value,i)=>{if(value===null||value===undefined){drawSegment();return;}segment.push({x:left+i*step,y:bottom-value/max*height,value,label:data[i].label});});drawSegment();
 const positions=[0,Math.floor((data.length-1)/3),Math.floor((data.length-1)*2/3),data.length-1];[...new Set(positions)].forEach(i=>{if(data[i])chart.append(svg("text",{x:left+i*step,y:212,"text-anchor":i===0?"start":i===data.length-1?"end":"middle"},data[i].label));});
 if(!known.length)chart.append(svg("text",{x:340,y:100,"text-anchor":"middle"},"Первые данные появятся после сбора статистики"));
}
document.querySelectorAll("[data-chart]").forEach(b=>b.addEventListener("click",()=>{document.querySelectorAll("[data-chart]").forEach(t=>{t.classList.toggle("active",t===b);t.setAttribute("aria-pressed",String(t===b));});renderChart(b.dataset.chart);}));
renderChart(currentChart);
try{const message=sessionStorage.getItem("admin-toast");if(message){sessionStorage.removeItem("admin-toast");toast(message);}}catch{}
})();
