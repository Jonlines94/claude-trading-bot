/* Session helper for every private page: adds the CSRF token to state-changing requests and sends the
   user to the login page when the session has expired. */
(function(){
  const csrf=()=>decodeURIComponent((document.cookie.match(/(?:^|; )hq_csrf=([^;]*)/)||[])[1]||"");
  const orig=window.fetch.bind(window);
  window.fetch=async(url,opt={})=>{
    const m=(opt.method||"GET").toUpperCase();
    if(!["GET","HEAD","OPTIONS"].includes(m)){opt.headers=Object.assign({},opt.headers||{},{"X-CSRF-Token":csrf()});
      if(opt.body&&typeof opt.body==="string"&&!(opt.headers["Content-Type"]))opt.headers["Content-Type"]="application/json"}
    const r=await orig(url,opt);
    if(r.status===401&&String(url).startsWith("/api/")&&!String(url).startsWith("/api/auth/login"))location.href="/login?next="+encodeURIComponent(location.pathname);
    return r};
})();
