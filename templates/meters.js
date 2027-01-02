// What's left for each paid service, live from the server (all hidden if it's offline). Each tile: what's left
// in dollars, then in the service's own unit and when it refills. A tile, or "What these mean", opens the details:
// how each service charges, this month's use, and how YouSNR's caps and the accounts refill. They sit in the
// page header, so they scroll away with it, and close once they're out of sight. Refreshed every minute.
(function(){
  var api=/^(localhost|127\.0\.0\.1)$/.test(location.hostname)?'':'https://api.yousnr.com';
  var m=document.getElementById('meters'),info=document.getElementById('meterinfo'),tog=document.getElementById('mitog');
  if(!m||!info)return;
  var btn=tog&&tog.querySelector('button'),box=info.parentNode;
  function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
  function setOpen(on){
    info.hidden=!on;
    if(btn){btn.setAttribute('aria-expanded',on);btn.textContent=on?'Hide details ▴':'What these mean ▾'}
    m.querySelectorAll('.meter').forEach(function(b){b.setAttribute('aria-expanded',on)});
  }
  function draw(j){
    var open=!info.hidden;
    m.innerHTML=j.tiles.map(function(t){
      return '<button type="button" class="meter'+(t.low?' low':'')+'" title="'+esc(t.note||'')+'" aria-controls="meterinfo" aria-expanded="'+open+'">'+
        '<span class="name">'+esc(t.name)+'</span> <b>'+esc(t.text)+'</b>'+(t.sub?'<span class="sub">'+esc(t.sub)+'</span>':'')+'</button>';
    }).join('');
    m.hidden=false;m.classList.toggle('three',j.tiles.length===3);   // three tiles: one row, not 2+1
    var d=j.details||[];
    info.innerHTML=d.map(function(s){
      return '<h4>'+esc(s.name)+(s.link?'<a href="'+esc(s.link)+'" target="_blank" rel="noopener">price list ↗</a>':'')+'</h4>'+
        s.lines.map(function(l){return '<div>'+esc(l)+'</div>'}).join('');
    }).join('')+(j.footnote?'<div class="mi-note">'+esc(j.footnote)+'</div>':'');
    if(tog)tog.hidden=!d.length;
    var low=j.tiles.some(function(t){return t.low}),s=document.getElementById('support');
    if(s){s.classList.toggle('low',low);s.querySelector('.lead').textContent=low?'♥ Running low. Help keep these topped up:':'♥ Keep these topped up:'}
  }
  function load(){
    fetch(api+'/api/meters').then(function(r){return r.ok?r.json():null})
      .then(function(j){if(j&&j.tiles&&j.tiles.length)draw(j)}).catch(function(){});
  }
  m.addEventListener('click',function(e){if(e.target.closest('.meter'))setOpen(info.hidden)});
  if(btn)btn.addEventListener('click',function(){setOpen(info.hidden)});
  if('IntersectionObserver' in window)new IntersectionObserver(function(es){   // scrolled out of sight: close
    if(!es[0].isIntersecting&&!info.hidden)setOpen(false);
  }).observe(box);
  load();
  setInterval(function(){if(document.visibilityState==='visible')load()},60000);
})();
