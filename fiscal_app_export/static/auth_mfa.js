'use strict';
(() => {
 const $=id=>document.getElementById(id);
 const error=$('mfaError'),status=$('mfaStatus');
 const forms=['mfaVerify','mfaStart','mfaConfirm','mfaRecovery'];
 let grant='',state=null;
 function show(id,description){
  forms.forEach(f=>$(f).hidden=f!==id);
  $('mfaDescription').textContent=description;
  $('mfaReplace').hidden=!(id==='mfaVerify'||(state&&state.verified&&!id));
  const input=$(id)?.querySelector('.auth-field:not([hidden]) input');
  if(input)input.focus();
 }
 function message(el,text){el.textContent=text;el.hidden=false;el.focus()}
 function clear(){error.hidden=true;status.hidden=true}
 async function post(path,payload){
  let response;
  try{response=await fetch(path,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})}
  catch{throw new Error('No hemos podido conectar. Comprueba tu conexión e inténtalo de nuevo.')}
  if(response.status===401&&response.redirected)throw new Error('Tu sesión ha caducado. Vuelve a iniciar sesión.');
  let data;try{data=await response.json()}catch{throw new Error('No hemos podido completar la solicitud. Inténtalo de nuevo.')}
  if(!response.ok)throw new Error(data.error||'No hemos podido completar la solicitud. Inténtalo de nuevo.');
  return data;
 }
 function startView(){
  $('mfaPasswordField').hidden=!state.password_account;
  $('mfaCurrentField').hidden=!state.enrolled;
  const ref=$('mfaReference');ref.hidden=!state.session_reference;
  ref.textContent=state.session_reference?(state.password_account
   ?'Referencia de esta sesión: '+state.session_reference+'. Si el responsable técnico la solicita, facilítasela.'
   :'Referencia de esta sesión: '+state.session_reference+'. Facilítala al responsable técnico: el código de autorización se emite para esta sesión.'):'';
  show('mfaStart',state.enrolled
   ?'Para cambiar de dispositivo necesitas un código de autorización y un código del dispositivo actual.'
   :'Tu cuenta de administración necesita un segundo factor. Para activarlo necesitas un código de autorización.');
 }
 function onSubmit(id,handler){
  $(id).addEventListener('submit',async e=>{
   e.preventDefault();clear();
   const button=$(id).querySelector('button[type=submit]');
   if(button.disabled)return;button.disabled=true;
   try{await handler()}catch(err){message(error,err.message)}finally{button.disabled=false}
  });
 }
 onSubmit('mfaVerify',async()=>{
  const data=await post('/api/mfa/verify',{code:$('mfaCode').value.trim()});
  location.assign(data.redirect_to);
 });
 onSubmit('mfaStart',async()=>{
  grant=$('mfaGrant').value.trim();
  const data=await post('/api/mfa/enroll/start',{grant,password:$('mfaPassword').value,code:$('mfaCurrent').value.trim()});
  ['mfaGrant','mfaPassword','mfaCurrent'].forEach(id=>$(id).value='');
  $('mfaSecret').value=data.secret;$('mfaUri').href=data.uri;
  show('mfaConfirm','Añade la clave a tu aplicación de autenticación e introduce el código que te muestre.');
 });
 onSubmit('mfaConfirm',async()=>{
  const data=await post('/api/mfa/enroll/confirm',{grant,code:$('mfaFirstCode').value.trim()});
  grant='';$('mfaSecret').value='';$('mfaFirstCode').value='';$('mfaUri').removeAttribute('href');
  const list=$('mfaRecoveryList');list.textContent='';
  data.recovery_codes.forEach(code=>{const li=document.createElement('li'),c=document.createElement('code');c.textContent=code;li.appendChild(c);list.appendChild(li)});
  if(!data.signed_in)$('mfaContinue').href='/login/';
  show('mfaRecovery','Guarda estos códigos de recuperación en un lugar seguro. Cada uno sirve una vez y no volverán a mostrarse.');
  $('mfaReplace').hidden=true;
 });
 $('mfaReplace').addEventListener('click',()=>{clear();startView()});
 $('mfaLogout').addEventListener('click',async()=>{
  clear();
  try{await post('/api/logout',{});location.assign('/login/')}catch(err){message(error,err.message)}
 });
 fetch('/api/mfa/status',{credentials:'same-origin'}).then(async r=>{
  const data=await r.json();
  if(!r.ok)throw new Error(data.error||'No hemos podido comprobar tu cuenta.');
  state=data;
  if(state.verified){show('','Ya has completado la verificación en esta sesión.');message(status,'Verificación completada.')}
  else if(state.enrolled)show('mfaVerify','Introduce el código de tu aplicación de autenticación para continuar.');
  else startView();
 }).catch(err=>{$('mfaDescription').textContent='';message(error,err.message)});
})();
