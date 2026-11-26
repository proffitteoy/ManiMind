/* ManiMind export adapter: the upstream template and cue engine stay intact. */
window.__swissClock=0;
performance.now=()=>window.__swissClock;
window.requestAnimationFrame=()=>0;
window.__sfx={pop(){},whoosh(){},swipe(){},type(){},ding(){},thud(){}};
const exportStyle=document.createElement('style');
const exportProfile=__MANIMIND_STYLE_PROFILE__;
exportStyle.textContent=`
#introZ,#hud{display:none!important}
#shot-content{position:absolute;inset:0}
*{transition:none!important;animation:none!important}
@font-face{font-family:Inter;src:local('Inter'),local('Arial')}
@font-face{font-family:'Noto Sans SC';src:local('Noto Sans SC'),local('Microsoft YaHei')}
@font-face{font-family:'IBM Plex Mono';src:local('IBM Plex Mono'),local('Consolas')}
#shot-content .h1{font-size:${exportProfile.sizes_px.title}px!important}
.corner{font-size:${exportProfile.sizes_px.source}px}
`;
document.head.appendChild(exportStyle);
