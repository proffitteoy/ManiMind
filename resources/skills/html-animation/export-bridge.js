/* ManiMind deterministic export of the selected AI_Animation card-wall template. */
window.__swissClock=0;
performance.now=()=>window.__swissClock;
window.requestAnimationFrame=()=>0;
window.__sfx={pop(){},whoosh(){},swipe(){},type(){},ding(){},thud(){}};
const exportStyle=document.createElement('style');
const exportProfile=__MANIMIND_STYLE_PROFILE__;
exportStyle.textContent=`
:root{--paper:${exportProfile.colors.paper};--card:${exportProfile.colors.card};--ink:${exportProfile.colors.ink};--accent:${exportProfile.colors.accent};--focus:${exportProfile.colors.focus}}
#introZ,#hud{display:none!important}
#cam{transform:none}
#shot-content{position:absolute;inset:0;font-family:'Microsoft YaHei',sans-serif;color:var(--ink)}
*{transition:none!important;animation:none!important}
#shot-content #head{position:absolute;left:64px;top:52px;z-index:20;display:inline-block;background:#211F1C;color:#F7ECD2;border-radius:8px;padding:14px 26px 12px;box-shadow:0 10px 24px rgba(60,45,15,.35);transform:rotate(-1.6deg)}
#shot-content .h1{font-family:'ZCOOL KuaiLe','Microsoft YaHei',sans-serif;font-size:${exportProfile.sizes_px.title}px;letter-spacing:2px;line-height:1.2}
#shot-content .eyebrow{font-family:'Baloo 2','Microsoft YaHei',sans-serif;font-size:24px;color:#F4C542;letter-spacing:2px}
:where(#shot-content #chart){position:absolute;inset:0}
#shot-content #chart.cardFrame{border-radius:22px;padding:11px;background:linear-gradient(135deg,#F7D774,#E8B93A 28%,#FFF3C4 50%,#D9A441 74%,#F7D774);box-shadow:0 22px 46px rgba(120,85,10,.42)}
#shot-content .cardInner{font-family:'Microsoft YaHei',sans-serif;font-size:${exportProfile.sizes_px.body}px;color:#211F1C}
#shot-content .cardName{font-size:${exportProfile.sizes_px.title}px}
#shot-content .cardName small,#shot-content .cardHead .no{font-size:${exportProfile.sizes_px.source}px}
#shot-content .attr{padding:12px 20px 12px 60px}
#shot-content .attr .lab{font-size:${exportProfile.sizes_px.label}px}
#shot-content .attr .txt{font-size:${exportProfile.sizes_px.body}px}
#shot-content .ctag{font-family:'Baloo 2','Microsoft YaHei',sans-serif;font-size:${exportProfile.sizes_px.label}px}
.corner{font-family:'Baloo 2','Microsoft YaHei',sans-serif;font-size:${exportProfile.sizes_px.source}px}
#src{text-transform:none;letter-spacing:normal;max-width:calc(100% - 520px);white-space:normal;line-height:1.3;text-align:right}
`;
document.head.appendChild(exportStyle);
// This template has a 1920 x 1080 stage; independent captions use 192 px
// and a 48 px bottom margin. Worker narration must stay above that band.
document.querySelector('#shot-content').dataset.manimindCaptionTop = '840';
