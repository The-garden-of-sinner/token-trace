"""HTML 样式表、设计令牌、骨架样式与 CSS 压缩工具（零外部依赖）。"""

# 设计令牌：分类色、语义色与主题。行内 style / SVG 一律引用变量，
# 深浅色只在 CSS 末尾的 media 里切换一次；估算值统一带 ≈ 前缀。
CSS = """
:root{
/* 让仍由浏览器绘制的控件（滚动条等）跟随页面明暗；日期 / 下拉已改为自绘 */
color-scheme:light;
/* 沿用原有舒适的暖调莫兰迪配色：浅白呼吸底 + 暖石顶栏/面板 + 暖宣纸卡片 + 暖燕麦凹槽，
   层次靠明度差与 10px 内嵌托盘间隔拉开，不再把顶栏和页面底做成同色灰。 */
--bg:#F4F3EF;--fg:#2C2C2A;--panel:#FAF9F6;--panel2:#FDFCF9;--track:#ECEAE3;
--line:#DFDDD5;--line2:#EAE8E0;--border:#CFCBC1;--muted:#5F5E5A;--faint:#888780;--dim:#B4B2A9;
--mosaic:#D9D6CC;
/* 主色是低饱和墨青，与五类数据色分开一档；文字链接用近墨灰，
   hover 才浮出墨青与细下划线，避免整页亮蓝/蓝紫的廉价感。 */
--accent:#2E7D74;--accent-d:#245F58;--accent-bg:#E8F2F0;--accent-fg:#1E5550;
--link:#3E4B4D;--link-h:#1D6C64;--rule:#C4D5D1;
--neg:#A32D2D;--neg2:#E24B4A;--neg-bg:#FCEBEB;--credit:#7A5326;
--warn:#C08A2E;--warn-bg:#F8EFE0;--warn-fg:#8A6220;--ok-bg:#E1F0EC;--ok-fg:#1F6155;
--part-bg:#ECEEF2;--part-fg:#59627A;--mark:#F2DFA0;
--p0:#1FA39A;--p1:#EF9F27;--p2:#3B82D6;
--p3:#8A63D2;--p4:#D26A9B;--p5:#5A9A58;
/* 预计算各平台会话行与徽章莫兰迪配色，切平台时 0 次 color-mix 运行时重算 */
--pw0-bg:#ECF4F1;--pw0-bd:#C0D6CE;--pw0-bar:#68BFB8;--pw0-hbg:#E1F0EC;--pw0-hbd:#87BEB4;--pt0-bg:#DEEFEB;--pt0-bd:#ACD0C7;--pt0-fg:#24766F;
--pw1-bg:#F9F4E9;--pw1-bd:#E5D5B9;--pw1-bar:#F2BD6C;--pw1-hbg:#F9F0DF;--pw1-hbd:#DFBC84;--pt1-bg:#F9EEDC;--pt1-bd:#E6CFA7;--pt1-fg:#A57328;
--pw2-bg:#EEF2F5;--pw2-bd:#C5D0D8;--pw2-bar:#7BA9E0;--pw2-hbg:#E4ECF3;--pw2-hbd:#93B0CD;--pt2-bg:#E1EAF3;--pt2-bd:#B4C6D8;--pt2-fg:#356195;
--pw3-bg:#F3F0F5;--pw3-bd:#D3CAD8;--pw3-bar:#AF95DD;--pw3-hbg:#EDE9F3;--pw3-hbd:#B4A3CC;--pt3-bg:#EBE6F2;--pt3-bd:#CABED7;--pt3-fg:#664E92;
--pw4-bg:#F7F1F1;--pw4-bd:#E0CCCE;--pw4-bar:#DF9AB9;--pw4-hbg:#F5E9EC;--pw4-hbd:#D3A6B5;--pt4-bg:#F5E7EB;--pt4-bd:#DEC0C8;--pt4-fg:#935270;
--pw5-bg:#EFF4EE;--pw5-bd:#C5D6C3;--pw5-bar:#82B880;--pw5-hbg:#E6F0E4;--pw5-hbd:#93BF91;--pt5-bg:#E4EFE3;--pt5-bd:#B5CEB3;--pt5-fg:#396D37;
/* 预计算块类型标签（16% --pX 混 --panel / 72% --pX 混 --fg），零 color-mix 运行时重算 */
--bk0-bg:#D7EBE7;--bk0-fg:#23827B;--bk1-bg:#F8EBD5;--bk1-fg:#B87F28;--bk2-bg:#DBE6F1;--bk2-fg:#376AA6;--bk3-bg:#E8E1F0;--bk3-fg:#7054A3;--bk4-bg:#F4E2E7;--bk4-fg:#A4597B;
/* 预计算热力图色阶（26%/46%/68%/92% --accent 混 --panel），零 color-mix 运行时重算 */
--hm1:#C5D9D4;--hm2:#9CC0BA;--hm3:#6FA59E;--hm4:#3E877E;
/* 设置入口专用莫兰迪灰绿与方块开关手柄色：跟纯白主背景拉开，又比数据色低一档 */
--upd-bg:#E8EEE8;--upd-bd:#C9D6CB;--sw-knob:#fff;--sw-bar-on:#2E7D74;
--shadow:0 1px 2px #0000000a,0 2px 8px #00000008;
/* 卡片投影：温和暖灰阴影，把莫兰迪托盘与卡片轻轻托起一层 */
--shadow-card:0 1px 3px rgba(44,42,38,.05),0 6px 18px rgba(44,42,38,.055);
/* 交互缓动：起步利落、收尾缓，hover / 点击反馈共用这条曲线 */
--ease:cubic-bezier(.22,.68,.24,1);
/* 入场缓动：交互曲线起步过猛（前 20% 就走完大半），用在 0.5s 的入场
   动画上会看成「啪一下就结束」。入场改用整段都有可见变化的标准曲线。 */
--ease-in:cubic-bezier(.4,0,.2,1);
--page-motion-duration:.64s;
--page-motion-exit:cubic-bezier(.32,.03,.16,1);
--page-motion-ease:var(--ease-in)
}
*{box-sizing:border-box}
/* 固定预留滚动条槽位：短平台（如仅 1–2 条会话的 ZCode/Codex）与长平台（全部/WorkBuddy）
   切换或首屏解析时，居中容器 .wrap 不再因滚动条显隐左右横跳 7–8px。 */
html{scrollbar-gutter:stable}
body{margin:0;padding:0 0 84px;font:14px/1.65 system-ui,-apple-system,"Noto Sans CJK SC",sans-serif;color:var(--fg);background:var(--bg)}
/* 全局兜底：提示条 / 折叠内容等内联 <a> 原先落回浏览器默认亮蓝，
   统一为近墨灰 + 淡色细下划线；下面各组件再用更高特异性覆盖。 */
a{color:var(--link);text-decoration-color:var(--rule);text-underline-offset:3px}
a:hover{color:var(--link-h)}
.wrap{max-width:1120px;margin:0 auto;padding:0 26px}
header{background:var(--panel);border-bottom:1px solid var(--line);padding:16px 0 13px;margin-bottom:20px}
header:has(.cfg[open]){position:relative;z-index:25}
header:has(.datepick[open]){position:relative;z-index:26}
header:has(.info-i:hover,.info-i:focus-visible){position:relative;z-index:24}
header:has(.upd-modal:target,.upd-result:target){position:relative;z-index:55}
header .wrap{display:grid;grid-template-columns:1fr auto;column-gap:24px;align-items:start}
.hd-top{display:contents}
.hdrow{display:contents}
.crumb{grid-column:1;grid-row:1;font-size:11.5px;color:var(--faint);margin:0 0 2px;line-height:1.35}
.crumb a{color:var(--link);text-decoration:none;text-underline-offset:3px}
.crumb a:hover{color:var(--link-h);text-decoration:underline;text-decoration-color:var(--rule)}
.crumb .sep{color:var(--dim);margin:0 6px}
h1{grid-column:1;grid-row:2;font-size:20px;font-weight:550;letter-spacing:-.01em;margin:0;line-height:1.35}
.hdrow h1{margin:0}
.sub{grid-column:1;grid-row:3;color:var(--muted);font-size:12px;margin:3px 0 0 0;text-align:left;max-width:none}
@media(max-width:720px){.sub{margin-left:0;text-align:left;max-width:none}}
/* 首页：平台切换与大标题同栏。这里自带一份分段控件样式，不依赖 CSS_INDEX
   片段是否加载；其余页面不渲染 .platbar，不受影响。 */
.sub.sub-wide{margin-left:0;text-align:left;max-width:none;margin-top:3px}
/* 页眉第 4 行：左侧时间范围、右侧平台切换，副标题下方左右对称 */
.timebar{grid-column:1;grid-row:4;justify-self:start;align-self:start;
 display:flex;align-items:center;flex-wrap:wrap;margin:9px 0 0 0}
.timebar .sfilt-g{justify-content:flex-start}
/* 平台切换与时间控件同排、右对齐 */
.platbar{grid-column:2;grid-row:4;justify-self:end;align-self:start;display:inline-flex;align-items:center;gap:8px;margin:9px 0 0 auto;flex-wrap:wrap}
.platbar .tb-lab{font-size:10.5px;letter-spacing:.06em;color:var(--faint)}
.platbar .tb-seg{display:inline-flex;background:var(--track);border-radius:999px;padding:2px;
 flex-wrap:wrap;justify-content:flex-end}
.platbar .tb-seg a,.platbar .tb-seg .off{display:inline-flex;align-items:center;gap:4px;padding:4px 10px 6px;border-radius:999px;font-size:10.5px;
 font-weight:500;color:var(--muted);white-space:nowrap}
.platbar .plat-ic{width:11px;height:11px;flex:none;color:var(--pc,currentColor);opacity:.85}
.platbar .tb-seg a.on .plat-ic{opacity:1}
.platbar .tb-seg .off .plat-ic{color:currentColor;opacity:.7}
.platbar .tb-seg a{position:relative;text-decoration:none;
 transition:background-color .28s var(--ease),color .28s var(--ease)}
.platbar .tb-seg a:hover{color:var(--link-h)}
.platbar .tb-seg a:active{background:var(--accent-bg);color:var(--accent-d)}
.platbar .tb-seg a.on{background:transparent;color:var(--accent-d);font-weight:500;box-shadow:none}
/* 首页页眉：平台条在上、时间条下一行右对齐；左侧只留隐私范围开关，与时间条同行左右呼应 */
header:has(.wrap.idx-hd){padding:21px 0 18px}
.idx-hd{grid-template-rows:16px auto auto auto;row-gap:10px;align-items:end}
.idx-hd .updbox{grid-column:2;grid-row:1;align-self:start;justify-self:end;margin-top:15px}
.idx-hd .platbar{grid-column:2;grid-row:3;align-self:center;margin:0}
.idx-hd .timebar{grid-column:2;grid-row:4;justify-self:end;align-self:end;
 justify-content:flex-end;margin:2px 0 0 0}
.idx-hd .timebar .sfilt-g{justify-content:flex-end}
.idx-hd .left-toggles{grid-column:1;grid-row:4;justify-self:start;align-self:end;
 display:inline-flex;align-items:center;gap:8px;margin:2px 0 0 0;flex-wrap:wrap}
.idx-hd .left-toggles .tb-lab{font-size:10.5px;letter-spacing:.06em;color:var(--faint)}
.plat-mark{position:absolute;inset:auto 9px 3px;height:2px;border-radius:2px;background:var(--pc,var(--accent));pointer-events:none}
/* 平台多、其中两个全称偏长：常规宽度一律显示全称，只有很窄的视口才换短名，
   免得把「大标题 + 平台」这一栏挤成两行；hover 的 title 始终给全称。 */
.platbar .pshort{display:none}
@media(max-width:900px){
 .platbar .pfull{display:none}
 .platbar .pshort{display:inline}
 .platbar .tb-seg a,.platbar .tb-seg .off{padding:4px 8px 6px}
}
/* 本机没有该平台的会话：不可点，靠 title 说明原因（无 X 会话记录） */
.platbar .tb-seg .off{color:var(--faint);opacity:.55;cursor:not-allowed;user-select:none}
@media(max-width:720px){
 header .wrap{display:flex;flex-direction:column;gap:8px}
 .hd-top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
 .hdrow{display:contents}
 .sub{order:2;margin-left:0}
 .timebar{order:3;margin:4px 0 0 0}
 .platbar{order:4;margin:4px 0 0 0}
 .idx-hd .left-toggles{order:2;align-self:flex-start;margin:0}
 .idx-hd .timebar{order:3;align-self:flex-end;justify-content:flex-end;margin:4px 0 0 0}
 .idx-hd .platbar{order:4;align-self:flex-end;margin:4px 0 0 0}
 .crumb{margin-bottom:0}
}
/* 页眉右上角版本徽章与设置齿轮入口：收起时并排展示当前版本号与「⚙ 设置」按钮 */
/* 版本号与设置按钮下移到标题行（第 2 行）并垂直居中，不再飘在面包屑那一行 */
.updbox{display:inline-flex;align-items:center;gap:7px;
 grid-column:2;grid-row:2;justify-self:end;align-self:center}
.hd-ver{display:inline-flex;align-items:center;height:21px;padding:0 7px;
 border:1px solid var(--line);border-radius:6px;background:var(--panel2);
 color:var(--muted);font:10.5px/1 ui-monospace,SFMono-Regular,Consolas,monospace;
 font-variant-numeric:tabular-nums;white-space:nowrap;letter-spacing:.01em}
.cfg{position:relative;display:inline-block}
.cfg[open]{z-index:25}
.cfg-btn{display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 11px 0 9px;
 border:1px solid var(--upd-bd);border-radius:7px;background:var(--upd-bg);
 box-shadow:var(--shadow);color:var(--fg);font-size:12.5px;font-weight:500;line-height:1;
 cursor:pointer;user-select:none;list-style:none;
 transition:border-color .2s var(--ease),background-color .2s var(--ease),color .2s var(--ease)}
.cfg-btn::-webkit-details-marker{display:none}
.cfg-gear{flex:none;width:16px;height:16px;color:var(--accent-d);
 transition:transform .28s var(--ease),color .2s var(--ease)}
.cfg:not([open])>.cfg-btn:hover{border-color:var(--accent);color:var(--accent-d)}
.cfg:not([open])>.cfg-btn:hover .cfg-gear{transform:rotate(36deg)}
.cfg[open]>.cfg-btn{border-color:var(--accent);background:var(--accent-bg);color:var(--accent-fg)}
.cfg[open]>.cfg-btn .cfg-gear{transform:rotate(60deg);color:var(--accent)}
.cfg[open]>.cfg-btn::before{content:"";position:fixed;inset:0;z-index:24;cursor:default}
.cfg-dot{width:6px;height:6px;border-radius:50%;background:var(--accent);
 box-shadow:0 0 0 2px var(--upd-bg);flex:none}
.cfg[open] .cfg-dot{box-shadow:0 0 0 2px var(--accent-bg)}
.cfg-pop{position:absolute;top:calc(100% + 8px);right:0;z-index:25;width:324px;
 max-width:calc(100vw - 32px);background:var(--panel2);border:1px solid var(--border);
 border-radius:14px;box-shadow:0 16px 40px rgba(0,0,0,.16),0 2px 8px rgba(0,0,0,.08);
 color:var(--fg);overflow:visible}
@keyframes cfgIn{from{opacity:0;transform:translateY(-6px) scale(.985)}to{opacity:1;transform:none}}
.cfg[open] .cfg-pop{animation:cfgIn .2s var(--ease) both}
.cfg-hd{display:flex;align-items:center;justify-content:space-between;gap:10px;
 padding:11px 14px 10px;background:var(--panel);border-bottom:1px solid var(--line);
 border-radius:13px 13px 0 0}
.cfg-title{font-size:13px;font-weight:600;color:var(--fg);letter-spacing:.01em}
.cfg-sec{padding:9px 8px 8px}
.cfg-sec+.cfg-sec{border-top:1px solid var(--line2)}
.cfg-lab{padding:0 8px 5px;font-size:10.5px;font-weight:600;letter-spacing:.06em;color:var(--faint)}
.cfg-item{display:flex;align-items:center;gap:9px;
 padding:7px 8px;border-radius:9px;color:var(--fg);text-decoration:none;
 transition:background-color .16s var(--ease),color .16s var(--ease)}
.act-form{display:contents;margin:0}
button.cfg-item,button.sw,button.sw-link,button.upd-ver,button.btn{font:inherit;cursor:pointer;appearance:none;-webkit-appearance:none}
button.cfg-item{width:100%;border:0;background:transparent;text-align:left}
button.sw,button.sw-link{padding:0;border:0;background:transparent;text-align:left}
.cfg-item:hover{background:var(--track)}
.cfg-item:hover>.cfg-ic{color:var(--accent-d)}
.cfg-meta{display:flex;flex-direction:column;gap:2px;min-width:0;flex:1}
.cfg-name,.sw-t,.sw-link{font-size:12.5px;font-weight:500;color:var(--fg);line-height:1.35}
.sw-link{text-decoration:none;transition:color .16s var(--ease)}
.sw-link:hover{color:var(--accent-d)}
.cfg-sub{font-size:11px;color:var(--faint);line-height:1.35}
.cfg-link{display:flex;align-items:center;gap:9px;padding:7px 8px;border-radius:9px;
 text-decoration:none;color:var(--fg);
 transition:background-color .16s var(--ease),color .16s var(--ease)}
.cfg-link:hover{background:var(--track);color:var(--accent-d)}
.cfg-link:hover .cfg-name,.cfg-link:hover .cfg-ic,.cfg-link:hover .cfg-ar{color:var(--accent-d)}
.cfg-row{padding:6px 8px}
.cfg-row .cfg-name{font-size:12px;font-weight:450}
.cfg-row>.cfg-ic{align-self:flex-start;margin-top:1px}
.cfg-row:has(.cfg-meta)>.cfg-tail{align-self:flex-start;margin-top:1px}
.cfg-ic{flex:none;color:var(--faint);transition:color .16s var(--ease)}
.cfg-tail{margin-left:auto;flex:none;display:inline-flex;align-items:center;gap:5px;
 font-size:11px;color:var(--faint);white-space:nowrap}
.cfg-ar{font-size:15px;line-height:1;color:var(--dim);transition:color .16s var(--ease)}
.cfg-tag{display:inline-flex;align-items:center;gap:4px;padding:1px 7px;border-radius:999px;
 font-size:10.5px;font-weight:500;background:var(--accent-bg);color:var(--accent-fg)}
.cfg-ft{display:flex;align-items:center;justify-content:space-between;gap:12px;
 padding:8px 14px;background:var(--panel);border-top:1px solid var(--line);
 border-radius:0 0 13px 13px;font-size:11.5px}
.cfg-ft-a{color:var(--muted);text-decoration:none;transition:color .16s var(--ease)}
.cfg-ft-a:hover{color:var(--accent-d)}
.cfg-ft-a.cfg-danger:hover{color:var(--neg)}
/* 开关：有竖柄的方块风格，轨道与滑块均用利落小圆角方块，滑块内置居中竖柄指示状态 */
.sw{display:inline-flex;align-items:center;text-decoration:none;white-space:nowrap}
.cfg-item.sw{display:flex;white-space:normal}
.sw:hover .sw-t{color:var(--accent-d)}
.sw:not(.sw-dis):hover .sw-tg{border-color:var(--accent)}
.sw-tg{position:relative;display:inline-block;flex:none;width:36px;height:20px;border-radius:5px;
 background:var(--track);border:1px solid var(--border);
 box-shadow:inset 0 1px 2px rgba(0,0,0,.07);
 transition:background-color .2s var(--ease),border-color .2s var(--ease)}
.sw-tg i{position:absolute;left:2px;top:2px;width:14px;height:14px;border-radius:3px;
 background:var(--sw-knob);border:1px solid var(--border);
 box-shadow:0 1px 2px rgba(0,0,0,.14);
 transition:transform .2s var(--ease),background-color .2s var(--ease),border-color .2s var(--ease)}
.sw-tg i::after{content:"";position:absolute;left:50%;top:2px;bottom:2px;width:2px;
 transform:translateX(-50%);border-radius:1px;background:var(--faint);
 transition:background-color .2s var(--ease)}
.sw.on .sw-tg{background:var(--accent);border-color:var(--accent);box-shadow:inset 0 1px 2px rgba(0,0,0,.12)}
.sw.on .sw-tg i{transform:translateX(16px);border-color:transparent;box-shadow:0 1px 3px rgba(0,0,0,.22)}
.sw.on .sw-tg i::after{background:var(--sw-bar-on)}
.sw-dis{cursor:not-allowed;opacity:.55}
.sw-dis:hover{background:transparent}
.perf-main{display:inline-flex;align-items:center;gap:5px}
.perf-dot{width:5px;height:5px;border-radius:50%;background:var(--accent);flex:none}
.tip-wrap{position:relative;display:inline-flex;align-items:center;outline:none}
.tip-ic{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;
 border-radius:50%;border:1px solid var(--border);background:var(--track);color:var(--faint);
 font-size:10px;font-weight:600;line-height:1;cursor:help;user-select:none;
 transition:border-color .16s var(--ease),color .16s var(--ease),background-color .16s var(--ease)}
.tip-wrap:hover .tip-ic,.tip-wrap:focus-within .tip-ic{border-color:var(--accent);color:var(--accent);background:var(--accent-bg)}
.tip-pop{position:absolute;top:calc(100% + 9px);left:-92px;width:288px;max-width:calc(100vw - 56px);
 padding:10px 12px;border-radius:9px;background:var(--panel);border:1px solid var(--border);
 box-shadow:0 8px 24px rgba(0,0,0,.16);color:var(--muted);font-size:11.5px;line-height:1.65;
 white-space:normal;text-align:left;z-index:40;opacity:0;visibility:hidden;pointer-events:none;
 transform:translateY(-4px);transition:opacity .16s var(--ease),transform .16s var(--ease),visibility .16s}
.tip-pop::before{content:"";position:absolute;top:-5px;left:95px;width:8px;height:8px;
 background:var(--panel);border-left:1px solid var(--border);border-top:1px solid var(--border);
 transform:rotate(45deg)}
.tip-pop::after{content:"";position:absolute;top:-11px;left:0;right:0;height:12px}
.tip-pop code{font-family:ui-monospace,monospace;font-size:11px;background:var(--track);
 color:var(--accent-d);padding:0 4px;border-radius:3px}
.tip-wrap:hover .tip-pop,.tip-wrap:focus-within .tip-pop{opacity:1;visibility:visible;pointer-events:auto;transform:none}
/* 手动检查更新药丸：跟版本号 code 块统一成灰底 + 细边框，有新版本时填实主色 */
.upd-ver{display:inline-flex;align-items:center;flex:none;padding:3px 10px;
 border:1px solid var(--upd-bd);border-radius:6px;background:var(--track);
 color:var(--accent-d);font-size:11.5px;font-weight:500;text-decoration:none;white-space:nowrap;
 transition:background-color .2s var(--ease),color .2s var(--ease),
 border-color .2s var(--ease)}
.upd-ver:hover{background:var(--accent);color:var(--bg);border-color:var(--accent)}
.upd-ver.upd-new{background:var(--accent);color:var(--bg);border-color:var(--accent);font-weight:600}
/* 当前版本只是设置顶栏的状态说明，用最轻的一档 */
.upd-cur{font-size:11.5px;color:var(--faint);font-variant-numeric:tabular-nums;white-space:nowrap}
/* 确认层：:target 显隐，遮罩与「取消」都是 href="#" 清掉 fragment 即收起，零脚本。
   遮罩单独成层（可点空白关闭），背景轻模糊；卡片只做一次轻微上浮，收尾克制。 */
.upd-modal{display:none;position:fixed;inset:0;z-index:30;
 align-items:center;justify-content:center;padding:20px}
.upd-modal:target{display:flex}
/* 检查结果浮窗：与确认层同款 :target 显隐，共用 .upd-scrim/.upd-card 皮肤 */
.upd-result{display:none;position:fixed;inset:0;z-index:31;
 align-items:center;justify-content:center;padding:20px}
.upd-result:target{display:flex}
.upd-scrim{position:absolute;inset:0;background:#0009;
 backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);
 animation:updFade .26s ease both}
.upd-card{position:relative;z-index:1;width:min(100%,392px);
 background:var(--panel2);border:1px solid var(--border);border-radius:16px;
 padding:24px 26px 20px;color:var(--fg);
 box-shadow:0 22px 60px #0004,0 2px 10px #0002,inset 0 1px 0 #ffffff66;
 animation:updRise .3s var(--ease-in) both}
@keyframes updFade{from{opacity:0}to{opacity:1}}
@keyframes updRise{from{opacity:0;transform:translateY(10px) scale(.98)}
 to{opacity:1;transform:none}}
.upd-eyebrow{display:flex;align-items:center;gap:7px;font-size:10.5px;
 letter-spacing:.14em;color:var(--accent-fg)}
.upd-dot{width:7px;height:7px;border-radius:50%;background:var(--accent);
 box-shadow:0 0 0 3px var(--accent-bg);flex:none}
.upd-title{font-size:17px;font-weight:600;line-height:1.4;
 margin:11px 0 8px;color:var(--fg)}
.upd-card p{font-size:12.5px;line-height:1.85;color:var(--muted);margin:0}
.upd-acts{display:flex;gap:9px;justify-content:flex-end;
 margin-top:20px;padding-top:16px;border-top:1px solid var(--line2)}
.upd-acts .btn{font-size:12px;padding:6px 16px;border-radius:8px;
 min-width:78px;text-align:center}
@media(prefers-reduced-motion:reduce){
 .sw-tg,.sw-tg i,.sw-tg i::after,.cfg-gear{transition:none}
 .cfg[open] .cfg-pop,.upd-scrim,.upd-card{animation:none}}
.badge{display:inline-block;font-size:10.5px;color:var(--ok-fg);background:var(--ok-bg);border-radius:9px;padding:0 8px;line-height:17px;margin-left:8px;vertical-align:2px}
h2{font-size:13px;font-weight:500;margin:24px 0 9px;padding-bottom:6px;border-bottom:1px solid var(--line);color:var(--fg)}
h2 small{font-weight:400;color:var(--dim);font-size:11.5px;margin-left:8px}
h3{font-size:12.5px;font-weight:500;margin:18px 0 7px;color:var(--fg)}
/* KPI 是一条连续数字带：1px 网格间隙露出底色当分隔线，换行也自动对齐，
   不再是一排各自带阴影的小方块。首页 hero 再覆盖成无边界版本。
   列宽不用等分：由 kpi() 按每格「文字宽度估算」算出 fr 表（--kcols），
   两位数的「会话」不会占掉和九位 token 一样的位置。 */
.kpi{display:grid;grid-template-columns:var(--kcols,repeat(6,minmax(0,1fr)));gap:1px;
 background:var(--line2);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin-bottom:16px;box-shadow:var(--shadow-card)}
.kpi div{background:var(--panel2);padding:10px 14px;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:2px}
.kpi b{display:block;font-size:18px;font-weight:550;line-height:1.35;letter-spacing:-.02em;
 font-variant-numeric:tabular-nums;white-space:nowrap}
/* 独立 KPI 带（如 /stats）切入时数字轻量上浮入场，带细微错峰；结束后释放合成层。 */
@keyframes tt-kpi-in{from{opacity:.18;transform:translateY(8px)}to{opacity:1;transform:none}}
.kpi b.kpi-value{animation:tt-kpi-in .52s var(--ease-in) backwards}
.kpi>div:nth-child(2) b.kpi-value{animation-delay:.02s}
.kpi>div:nth-child(3) b.kpi-value{animation-delay:.04s}
.kpi>div:nth-child(4) b.kpi-value{animation-delay:.06s}
.kpi>div:nth-child(5) b.kpi-value{animation-delay:.08s}
.kpi>div:nth-child(6) b.kpi-value{animation-delay:.1s}
.kpi>div:nth-child(n+7) b.kpi-value{animation-delay:.12s}
.hero .kpi b.kpi-value{animation:none}
.kpi span{font-size:12.5px;line-height:1.4;letter-spacing:.015em;color:var(--muted);
 display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* KPI 标签前的小图标盒：选择器特异性高于 .kpi span，确保 inline-flex 与间距生效 */
.kpi .kpi-lb{display:inline-flex;align-items:center;justify-content:center;gap:9px;
 vertical-align:middle;max-width:100%}
.kpi .kpi-ic{display:inline-flex;align-items:center;justify-content:center;flex:none;
 width:20px;height:20px;border-radius:6px;background:var(--track);
 color:var(--kc,var(--accent-d))}
.kpi .kpi-ic svg{width:12px;height:12px;display:block}
.hero .kpi .kpi-ic{width:20px;height:20px;border-radius:6px}
@media(max-width:980px){.kpi{grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}.kpi .kpi-span{grid-column:auto!important}}
@media(max-width:640px){.kpi{grid-template-columns:repeat(2,minmax(0,1fr))}}
.compose{display:flex;height:19px;border-radius:5px;overflow:hidden;background:var(--track);margin-bottom:6px}
.compose i{display:block;height:100%;transform-origin:left center;animation:tt-bar .68s var(--ease-in) backwards}
@keyframes tt-bar{from{transform:scaleX(.02)}}
.legend{font-size:11px;color:var(--muted);margin-bottom:12px;display:flex;gap:12px;flex-wrap:wrap}
.legend span{display:inline-flex;align-items:center;gap:5px}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px}
.legend b{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.note{background:var(--accent-bg);border-left:2px solid var(--accent);padding:9px 13px;border-radius:0 7px 7px 0;font-size:12px;color:var(--accent-fg);margin-bottom:16px}
.warn{background:var(--warn-bg);border-left:2px solid var(--warn);padding:9px 13px;border-radius:0 7px 7px 0;font-size:12px;color:var(--credit);margin-bottom:16px}
.fine{color:var(--faint);font-size:11px}
/* 检索区：无外框、单行——匹配方式 / 范围在左，输入框吃掉剩余宽度，按钮贴右。
   窄屏放不下时 sb-main 整体折到下一行，不会把输入框压成一条缝。 */
form.searchbox{display:flex;flex-direction:row;align-items:center;gap:10px;
 flex-wrap:wrap;background:transparent;border:0;padding:0;margin:0 0 18px}
.sb-tools{display:flex;align-items:center;gap:9px;flex-wrap:wrap;flex:none}
.sb-main{display:flex;gap:8px;align-items:center;flex:1 1 340px;min-width:0;flex-wrap:nowrap}
form.searchbox input[type=text],form.searchbox input[type=password]{flex:1;min-width:220px;padding:11px 16px;
 border:1px solid transparent;border-radius:11px;font:13px inherit;
 background:var(--track);color:var(--fg);box-shadow:inset 0 1px 2px #0000000a;
 transition:border-color .28s var(--ease),background-color .28s var(--ease),box-shadow .28s var(--ease)}
form.searchbox input[type=text]::placeholder{color:var(--faint)}
form.searchbox input[type=text]:focus,form.searchbox input[type=password]:focus{outline:none;border-color:var(--accent);background:var(--bg);box-shadow:0 0 0 3px var(--accent-bg)}
/* 自绘下拉：原生 <select> 的弹层由浏览器绘制，黑边 / 直角改不掉；
   details + 链接菜单零脚本，圆角、阴影、选中态都可控。 */
.sb-lab{font-size:10.5px;color:var(--faint);font-weight:500;letter-spacing:.03em}
.pick{position:relative;display:inline-block}
.pick>summary{display:flex;align-items:center;list-style:none;cursor:pointer;
 padding:6px 28px 6px 12px;border:1px solid transparent;border-radius:999px;
 background:var(--track);color:var(--muted);font-size:11px;position:relative;user-select:none}
.pick>summary::-webkit-details-marker{display:none}
.pick>summary::after{content:"";position:absolute;right:11px;top:50%;width:6px;height:6px;
 border-right:1.4px solid currentColor;border-bottom:1.4px solid currentColor;
 transform:translateY(-70%) rotate(45deg);transition:transform .24s var(--ease)}
.pick[open]>summary::after{transform:translateY(-30%) rotate(-135deg)}
.pick>summary:hover{border-color:var(--line);color:var(--fg)}
.pick[open]>summary{border-color:var(--accent);color:var(--fg);background:var(--bg)}
.pickmenu{position:absolute;z-index:30;top:calc(100% + 5px);left:0;
 min-width:max(100%,150px);padding:5px;background:var(--panel);
 border:1px solid var(--line);border-radius:11px;
 box-shadow:0 10px 28px #00000024,0 2px 6px #00000014;
 display:flex;flex-direction:column;gap:1px}
.pickmenu a{padding:7px 11px;border-radius:7px;color:var(--fg);
 text-decoration:none;font-size:12px;white-space:nowrap}
.pickmenu a:hover{background:var(--accent-bg);color:var(--accent-fg)}
.pickmenu a.on{background:var(--accent);color:var(--bg);font-weight:500}
@keyframes pick-in{from{opacity:0;transform:translateY(-5px)}to{opacity:1;transform:none}}
.pick[open] .pickmenu{animation:pick-in .28s var(--ease-in) backwards}
.modepick{display:inline-flex;gap:2px;background:var(--track);border-radius:999px;padding:3px}
.modepick label{position:relative;cursor:pointer}
.modepick input{position:absolute;opacity:0;width:0;height:0}
.modepick label>span{display:block;padding:5px 14px;border-radius:999px;font-size:11px;
 color:var(--muted);transition:background-color .28s var(--ease),color .28s var(--ease),box-shadow .28s var(--ease)}
.modepick input:checked + span{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.modepick input:focus-visible + span{outline:2px solid var(--accent);outline-offset:2px}
form.searchbox button{background:var(--accent);color:var(--panel2);border:1px solid var(--accent);
 padding:10px 22px;border-radius:11px;font:12px inherit;font-weight:500;box-shadow:0 1px 2px rgba(44,42,38,.12),0 3px 10px color-mix(in srgb,var(--accent) 22%,transparent)}
form.searchbox button:hover{background:var(--link-h);border-color:var(--link-h);color:var(--bg)}
/* 自绘日期选择：原生 <input type=date> 的日历弹层由浏览器绘制，
   那圈直角黑边是浏览器 UI 层，color-scheme 只能改配色、改不掉边框。
   改成 details + 链接日历：零脚本，圆角 / 阴影 / 选中态完全可控。 */
.datepick{position:relative;display:inline-block}
.datepair{display:inline-flex;align-items:center;gap:6px;position:relative}
@media(max-width:720px){
 .datepair .datepick{position:static}
 .datepair:has(.datepick[open]){z-index:40}
}
.datepick[open]{z-index:40}
.datepick>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:5px;
 height:28px;padding:0 12px;
 border:1px solid transparent;border-radius:999px;background:var(--track);
 color:var(--muted);font-size:11px;white-space:nowrap;user-select:none;
 font-variant-numeric:tabular-nums;line-height:1}
.datepick>summary .dp-ic{width:12px;height:12px;flex:none;color:var(--faint)}
.datepick>summary::-webkit-details-marker{display:none}
.datepick>summary:hover{border-color:var(--line);color:var(--fg)}
.datepick[open]>summary{border-color:var(--accent);color:var(--fg);background:var(--bg)}
.calpop{position:absolute;z-index:40;top:calc(100% + 6px);left:0;width:226px;
 padding:10px;background:var(--panel);border:1px solid var(--line);
 border-radius:11px;box-shadow:0 10px 28px #00000024,0 2px 6px #00000014;
 animation:pick-in .24s var(--ease-in) backwards}
.calhd{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
.calhd b{font-size:11.5px;font-weight:600}
.calhd a{display:inline-flex;align-items:center;justify-content:center;
 width:22px;height:22px;border-radius:6px;color:var(--muted);text-decoration:none;font-size:15px}
.calhd a:hover{background:var(--accent-bg);color:var(--accent-fg)}
.calgrid{display:grid;grid-template-columns:repeat(7,1fr);gap:2px}
.calw,.cald{display:flex;align-items:center;justify-content:center;height:26px;
 font-size:11px;border-radius:6px}
.calw{color:var(--faint);font-size:10px}
.cald{color:var(--fg);text-decoration:none;font-variant-numeric:tabular-nums}
.cald:hover{background:var(--accent-bg);color:var(--accent-fg)}
.cald.out{color:var(--dim);opacity:.55}
.cald.today{box-shadow:inset 0 0 0 1px var(--accent)}
.cald.on{background:var(--accent);color:var(--bg);font-weight:600}
.cald.on:hover{background:var(--accent-d);color:var(--bg)}
.calft{display:flex;justify-content:space-between;margin-top:8px;padding-top:7px;
 border-top:1px solid var(--line2)}
.calft a{font-size:11px;color:var(--link);text-decoration:none}
.calft a:hover{color:var(--link-h)}
.sb-sep{color:var(--faint);font-size:11px}
.sfilt{display:flex;align-items:center;gap:8px 10px;flex-wrap:wrap;margin:-8px 0 14px;
 padding:8px 12px;border:1px solid var(--line2);border-radius:10px;background:var(--panel2)}
.sfilt-g{display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap}
.sfilt-sep{width:1px;height:14px;background:var(--line);flex:none}
.pick.on>summary,.datepick.on>summary{border-color:var(--accent);color:var(--accent-fg);background:var(--accent-bg);font-weight:500}
.pick-custom{display:flex;align-items:center;gap:4px;margin-top:4px;padding-top:5px;border-top:1px solid var(--line2)}
.pick-custom input{width:64px;height:26px;padding:0 6px;border:1px solid var(--line);border-radius:6px;
 background:var(--bg);color:var(--fg);font:11.5px inherit;font-variant-numeric:tabular-nums}
.pick-custom input:focus{outline:none;border-color:var(--accent)}
.pick-custom button{height:26px;padding:0 9px;border-radius:6px;font-size:11px;background:var(--accent);
 color:var(--bg);border-color:var(--accent)}
.pick-custom button:hover{background:var(--link-h);border-color:var(--link-h);color:var(--bg)}
.tquick{display:inline-flex;background:var(--track);border-radius:999px;padding:2px}
.tquick a{padding:3px 9px;border-radius:999px;font-size:11px;color:var(--muted);text-decoration:none;
 white-space:nowrap;transition:background-color .2s var(--ease),color .2s var(--ease)}
.tquick a:hover{color:var(--link-h)}
.tquick a.on{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
/* 口径 / 范围模式开关：圆角收小，更接近方形键帽；时间预设仍保持圆形胶囊 */
.tquick.mode{border-radius:6px}
.tquick.mode a{border-radius:4px}
.info-i{display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;
 border-radius:50%;border:1px solid var(--line);color:var(--faint);font-size:10px;
 font-weight:600;line-height:1;cursor:help;user-select:none;flex:none;
 transition:color .2s var(--ease),border-color .2s var(--ease)}
.info-i:hover,.info-i:focus-visible{color:var(--fg);border-color:var(--accent);outline:none}
.info-i[data-tip]:hover::after,.info-i[data-tip]:focus-visible::after{max-width:260px}
header .info-i[data-tip]::after{bottom:auto;top:calc(100% + 6px)}
.left-toggles .info-i[data-tip]::after{left:0;transform:none}
.sfilt-reset{margin-left:auto;font-size:11px;color:var(--muted);text-decoration:none;padding:3px 10px;
 border:1px solid var(--line);border-radius:999px;white-space:nowrap}
.sfilt-reset:hover{color:var(--link-h);border-color:var(--accent)}
button,.btn{display:inline-block;padding:6px 13px;border:1px solid var(--border);border-radius:7px;background:var(--bg);color:var(--fg);font:12px inherit;text-decoration:none;cursor:pointer}
button:hover,.btn:hover{border-color:var(--accent);color:var(--link-h);background:var(--accent-bg)}
.btn.on{background:var(--accent);color:var(--bg);border-color:var(--accent)}
.tabs{display:flex;gap:6px;margin:14px 0;flex-wrap:wrap}
.row{display:grid;grid-template-columns:var(--cols,1fr);align-items:center;gap:9px;padding:7px 11px;border:1px solid var(--line);border-radius:7px;margin-bottom:4px;background:var(--panel2);color:var(--fg);font-size:12px;contain:layout style;content-visibility:auto;contain-intrinsic-size:auto 38px}
/* 搜索卡片高度随摘要行数波动大，关闭离屏跳过避免滚动高度跳变；悬停去掉阴影避免滑过指针逐行重绘。 */
.row.srow{display:block;padding:9px 12px;content-visibility:visible}
@media(max-width:760px){.row{grid-template-columns:1fr auto!important;gap:6px;flex-wrap:wrap}.row .grow{grid-column:1/-1}}
.row:hover{border-color:var(--accent);background:var(--panel);color:var(--fg);box-shadow:none}
.row .grow{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row a,.row a:visited{color:var(--link);text-decoration:none;text-underline-offset:3px}
.row a:hover{color:var(--link-h);text-decoration:underline;text-decoration-color:var(--rule)}
.row .num{font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.row .num.credit{color:var(--credit);font-weight:500}
.row.bad{border-left:3px solid var(--neg2)}
.row.warn2{border-left:3px solid var(--warn)}
.attrib{margin:0 0 16px;border:1px solid var(--line);border-radius:9px;
 background:var(--panel2);overflow:hidden}
.attrib>summary{list-style:none;cursor:pointer;display:flex;flex-wrap:wrap;
 align-items:center;gap:5px;padding:8px 12px;font-size:12px;color:var(--muted)}
.attrib>summary::-webkit-details-marker{display:none}
.attrib>summary::before{content:"▸";color:var(--faint);font-size:10px}
.attrib[open]>summary::before{content:"▾"}
.attrib>summary b{color:var(--fg);font-weight:600}
.attrib>summary small{margin-left:auto;color:var(--faint);font-size:11px}
.attrib-in{padding:0 12px 10px}
.attrib .row{background:var(--bg);border-color:var(--line2)}
.attrib .row:hover{border-color:var(--line2);background:var(--bg)}
.attrib .row.hd{background:none;border-color:transparent;padding:1px 11px;
 margin-bottom:2px;font-size:10.5px;color:var(--faint)}
.attrib .row.hd .num{font-size:10.5px;color:var(--faint)}
.idx{color:var(--faint);font-size:11.5px;min-width:38px;font-variant-numeric:tabular-nums}
.bar{height:9px;background:var(--track);border-radius:3px;overflow:hidden;display:flex;min-width:60px}
.bar i{display:block;height:100%}
.bar .h{background:var(--accent)}.bar .m{background:var(--warn)}
a:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.trow{display:grid;grid-template-columns:56px 44px 56px 82px 76px 64px 68px 68px;gap:7px;padding:5px 9px;border-bottom:1px solid var(--line2);font-size:11.5px;contain:layout style}
.trow.hd{color:var(--muted);font-weight:500;background:var(--panel)}
.trow .num{text-align:right;font-variant-numeric:tabular-nums}
.chip{display:inline-block;font-size:10.5px;padding:0 7px;border-radius:9px;line-height:17px;white-space:nowrap}
.chip.hit{background:var(--accent-bg);color:var(--accent-d)}.chip.miss{background:var(--warn-bg);color:var(--warn-fg)}
.chip.part{background:var(--part-bg);color:var(--part-fg)}.chip.none{background:var(--track);color:var(--faint)}
.chip.cold{background:var(--neg-bg);color:var(--neg)}
.chip.t{background:var(--track);color:var(--muted)}
/* 轮来源标签：真人输入用实心主色，其余按来源淡底区分 */
.chip.ku{background:var(--accent);color:var(--bg);font-weight:600}
.chip.kt{background:var(--warn-bg);color:var(--warn-fg)}
.chip.kc{background:var(--part-bg);color:var(--part-fg)}
.chip.ki,.chip.ko{background:var(--track);color:var(--muted)}
/* 会话列表：子代理会话与其派生主会话；平台徽章自带线性 logo 与低饱和同系底色 */
.chip.ks{background:var(--part-bg);color:var(--part-fg)}
.chip.km{background:var(--accent-bg);color:var(--accent-fg)}
.chip.plat-tag{display:inline-flex;align-items:center;gap:4px;padding:0 7px 0 5px;height:18px;
 line-height:1;border-radius:999px;font-weight:500;letter-spacing:.01em;vertical-align:middle;
 background:var(--pt-bg,var(--part-bg));border:1px solid var(--pt-bd,var(--line));color:var(--pt-fg,var(--part-fg))}
.chip.plat-tag .plat-ic{width:11px;height:11px;flex:none;opacity:.92}
[data-plat="workbuddy"]{--pc:var(--p0);--pt-bg:var(--pt0-bg);--pt-bd:var(--pt0-bd);--pt-fg:var(--pt0-fg)}
[data-plat="zcode"]{--pc:var(--p1);--pt-bg:var(--pt1-bg);--pt-bd:var(--pt1-bd);--pt-fg:var(--pt1-fg)}
[data-plat="codex"]{--pc:var(--p2);--pt-bg:var(--pt2-bg);--pt-bd:var(--pt2-bd);--pt-fg:var(--pt2-fg)}
[data-plat="dsh"]{--pc:var(--p3);--pt-bg:var(--pt3-bg);--pt-bd:var(--pt3-bd);--pt-fg:var(--pt3-fg)}
[data-plat="antigravity"]{--pc:var(--p4);--pt-bg:var(--pt4-bg);--pt-bd:var(--pt4-bd);--pt-fg:var(--pt4-fg)}
[data-plat="opencode"]{--pc:var(--p5);--pt-bg:var(--pt5-bg);--pt-bd:var(--pt5-bd);--pt-fg:var(--pt5-fg)}
/* 块类型标签：与全库画像图例 / 上下文趋势带共用 --p0..--p4，
   tool_result / injected / user / tool_call / assistant 各一色，深浅主题自动跟随。
   使用预计算 sRGB 令牌 --bk0..--bk4，避免每屏 40+ 个芯片触发运行时 color-mix。 */
.chip.bk0{background:var(--bk0-bg);color:var(--bk0-fg)}
.chip.bk1{background:var(--bk1-bg);color:var(--bk1-fg)}
.chip.bk2{background:var(--bk2-bg);color:var(--bk2-fg)}
.chip.bk3{background:var(--bk3-bg);color:var(--bk3-fg)}
.chip.bk4{background:var(--bk4-bg);color:var(--bk4-fg)}
/* 多选种类下拉：勾标记让「已选中的多类」一眼可辨，不再像单选 */
.pickmenu a.on::before{content:"✓";margin-right:6px;font-weight:600}
.row.subagent{border-left:2px solid var(--p3)}
/* 首页子代理树：父行下缩进挂载，纯 details 折叠，零脚本 */
.subtree{margin:2px 0 7px 16px;padding-left:14px;border-left:1px solid var(--line2)}
.subtree>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:8px;font-size:10.5px;color:var(--faint);padding:3px 0 5px}
.subtree>summary::-webkit-details-marker{display:none}
.subtree>summary .st-n:before{content:"▸ ";color:var(--p3)}
.subtree[open]>summary .st-n:before{content:"▾ "}
.subtree>summary .st-h{margin-left:auto}
.subtree[open]>summary .st-h{font-size:0}
.subtree[open]>summary .st-h:after{content:"收起";font-size:10px}
.subtree .row.subagent{margin-bottom:3px;background:var(--panel2)}
.subtree .row .branch{color:var(--p3);font-weight:600;margin-right:6px}
.row .grow>.chip{margin-right:7px;vertical-align:1px}
.row .grow>.chip.plat-tag{vertical-align:middle}
.session-row .shead{display:flex;align-items:center;gap:7px;min-width:0}
.session-row .shead>.chip,.session-row .shead>.branch{flex:none;margin-right:0}
.session-row .shead>b{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.note .chip{margin-right:9px;vertical-align:1px}
.cmd{display:block;font:11px/1.5 ui-monospace,"Noto Sans Mono CJK SC",monospace;color:var(--muted);word-break:break-all;margin-top:3px}
.pager{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:16px 0 6px;font-size:12px;color:var(--muted)}
.pager .info{margin:0 8px;font-variant-numeric:tabular-nums}
.pager .btn{min-width:64px;text-align:center}
.pager .btn.off{opacity:.35;pointer-events:none}
.pager .pgset{display:inline-flex;align-items:center;gap:3px;flex-wrap:wrap}
.pager .pg{display:inline-flex;align-items:center;justify-content:center;
 min-width:26px;height:24px;padding:0 7px;border:1px solid var(--line2);
 border-radius:6px;color:var(--link);text-decoration:none;
 font-variant-numeric:tabular-nums;white-space:nowrap}
.pager .pg:hover{background:var(--track);border-color:var(--upd-bd)}
.pager .pg.on{background:var(--accent);border-color:var(--accent);
 color:var(--bg);font-weight:600}
.pager .pg.off{opacity:.35;pointer-events:none}
.pager .pg-gap{color:var(--dim);padding:0 2px;user-select:none}
.pager .pgjump{display:inline-flex;align-items:center;gap:5px;margin-left:4px}
.pager .pgjump input{width:58px;height:24px;padding:0 6px;border:1px solid var(--line2);
 border-radius:6px;background:var(--panel2);color:var(--fg);font:inherit;
 font-variant-numeric:tabular-nums}
.pager .pgjump button{height:24px;padding:0 9px;border:1px solid var(--line2);
 border-radius:6px;background:var(--panel2);color:var(--fg);font:inherit;cursor:pointer}
.pager .pgjump button:hover{background:var(--track)}
pre.text{margin:12px 0;padding:13px 15px;background:var(--panel);border:1px solid var(--line);border-radius:8px;
  font:12px/1.7 ui-monospace,"Noto Sans Mono CJK SC",monospace;white-space:pre-wrap;word-break:break-word;overflow:auto;max-height:70vh}
mark{background:var(--mark);color:var(--fg);padding:0 1px;border-radius:2px}
.snip{font:11.5px/1.6 ui-monospace,"Noto Sans Mono CJK SC",monospace;color:var(--muted);
  background:var(--panel);border-radius:5px;padding:6px 9px;margin-top:4px;word-break:break-word}
.split{display:flex;align-items:center;gap:8px;font-size:11px;color:var(--warn-fg);margin:10px 0}
.split:before,.split:after{content:"";flex:1;height:1px;background:var(--warn);opacity:.5}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:6px 9px;border-bottom:1px solid var(--line2);font-variant-numeric:tabular-nums}
th{color:var(--muted);font-weight:500;font-size:11.5px;background:var(--panel)}
td.r,th.r{text-align:right}
footer{margin-top:26px;padding-top:10px;border-top:1px solid var(--line2);font-size:11px;color:var(--dim);display:flex;gap:14px;flex-wrap:wrap}
.foot-copy{font-size:10.5px;color:var(--faint)}
/* 品牌签名与左侧说明文字隔离：细竖线 + 自动外边距推到右侧，
   项目名等宽加粗、版本号做细边框胶囊，不靠大字或高饱和抢主内容。 */
.foot-brand{display:inline-flex;align-items:center;gap:9px;margin-left:auto;
 padding-left:16px;border-left:1px solid var(--border);white-space:nowrap}
.foot-brand b{font:600 12px/1.3 ui-monospace,"Noto Sans Mono CJK SC",monospace;
 letter-spacing:.04em;color:var(--fg)}
.foot-brand i{font:500 10.5px/1.4 ui-monospace,"Noto Sans Mono CJK SC",monospace;
 font-style:normal;color:var(--accent-fg);background:var(--accent-bg);
 border:1px solid var(--rule);border-radius:999px;padding:1px 9px}
footer a{color:var(--faint);text-decoration:none}
.foot-stop{margin-left:10px}
.foot-stop a:hover{color:var(--credit)}
footer a:hover{color:var(--link-h)}
/* 更新提示：只在真的查到新版本时出现，一条可点的窄条，不占固定高度。
   没有新版时 update_banner() 返回空串，整条 CSS 不产生任何盒子。 */
.upd{display:flex;align-items:center;gap:9px;margin:0 0 14px;padding:8px 12px;
 border:1px solid var(--accent);border-radius:8px;background:var(--panel2);
 font-size:11.5px;color:var(--fg);text-decoration:none;
 transition:background-color .2s var(--ease)}
.upd b{font-weight:600;color:var(--accent)}
.upd span{color:var(--muted)}
.upd i{margin-left:auto;font-style:normal;color:var(--accent)}
.upd:hover{background:var(--track)}
details.grp{margin-bottom:12px;border:1px solid var(--line);border-radius:11px;overflow:hidden;background:var(--panel2)}
details.grp>summary{padding:10px 14px;cursor:pointer;list-style:none;background:var(--panel);border-bottom:1px solid var(--line2);font-size:12.5px;font-weight:500}
details.grp:not([open])>summary{border-bottom-color:transparent}
details.grp>summary::-webkit-details-marker{display:none}
details.grp>summary small{color:var(--dim);font-weight:400;margin-left:8px}
details.grp .in{padding:9px 11px 5px}
code{font:11.5px ui-monospace,monospace;background:var(--track);padding:1px 4px;border-radius:3px}
/* 胶囊里的版本号走 markdown 行内代码那套：等宽字 + 灰底小块 + 1px 细边框。
   沿用全局 code 的 --track 灰底，收紧圆角与 padding 让它紧凑；描边用胶囊
   边框色，把小块从灰绿底上轻轻托起；字色用主色，像一段被引用的代码。 */
.upd-cur code{background:var(--track);color:var(--accent-d);padding:0 4px;
 border:1px solid var(--upd-bd);border-radius:2px}
.apirow{display:grid;grid-template-columns:minmax(260px,1.15fr) 1.85fr;gap:10px 18px;align-items:start;padding:8px 10px;border-bottom:1px solid var(--line2);font-size:12px}
.apirow>*{min-width:0}
.apirow code{background:none;padding:0;color:var(--link);overflow-wrap:anywhere;line-height:1.5}
.apirow>span{overflow-wrap:break-word;line-height:1.55}
@media(max-width:760px){.apirow{grid-template-columns:1fr;gap:4px}}
/* 平台标记、图表和读数共用一段过渡。月历和环图随三列图表一起移动。 */
@media screen and (prefers-reduced-motion:no-preference){
 @view-transition{navigation:auto}
 :root{view-transition-name:none}
 .kpi{view-transition-name:trace-kpi}
 .plat-mark{view-transition-name:trace-platform}
 .ovgrid{view-transition-name:trace-overview}
 ::view-transition{pointer-events:none}
 ::view-transition-group(trace-overview){animation-duration:var(--page-motion-duration);animation-timing-function:var(--page-motion-ease)}
 ::view-transition-old(trace-overview){animation:tt-overview-out .18s cubic-bezier(.4,0,1,1) both;mix-blend-mode:normal}
 ::view-transition-new(trace-overview){animation:tt-overview-in .52s .08s var(--page-motion-ease) both;mix-blend-mode:normal}
 ::view-transition-old(trace-overview):only-child{animation-duration:.18s}
 ::view-transition-group(trace-kpi){animation-duration:.24s;animation-timing-function:var(--ease)}
 :root:has(.hero)::view-transition-group(trace-kpi),::view-transition-group(trace-platform){
  animation-duration:var(--page-motion-duration);animation-timing-function:var(--page-motion-ease)
 }
 ::view-transition-old(trace-platform){animation:none;opacity:0}
 ::view-transition-old(trace-platform):only-child{animation:tt-overview-out .18s var(--ease-in) both}
 ::view-transition-new(trace-platform){animation:none}
 :root:active-view-transition .hero{transition:none;opacity:1;transform:none}
 /* 切平台过渡期间不冻结环图：::view-transition-new(trace-overview) 为实时渲染，
    让 .donut-arcs 与淡入同拍起步（.08s）、同拍收尾，彻底消除等过渡结束再重扫的半拍延迟。 */
 @supports (view-transition-class:metric-value){
  .hero .kpi,.kpi[data-anim="1"]{view-transition-name:none}
  .kpi-value{view-transition-name:var(--metric-name);view-transition-class:metric-value}
  ::view-transition-group(.metric-value){animation-duration:var(--page-motion-duration);animation-timing-function:var(--page-motion-ease)}
  ::view-transition-old(.metric-value){animation:none;opacity:0;mix-blend-mode:normal}
  ::view-transition-new(.metric-value){animation:none;opacity:1;mix-blend-mode:normal}
  /* 旧读数 180ms 内平滑退场，新读数延迟 100ms 柔和滑入，与概览和扫环同拍收尾。 */
  ::view-transition-old(.metric-value):only-child{animation:tt-value-out .18s cubic-bezier(.4,0,1,1) both}
  ::view-transition-new(.metric-value):only-child{animation:tt-value-in .48s .1s var(--ease-in) both}
 }
 /* 设置弹层 / 弹窗 / 下拉打开时撤销底部读数与图表的 view-transition-name，
    避免切换页面或合成层提升时把 .kpi-value / .ovgrid 提到顶层穿透盖在菜单上。 */
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .kpi,
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .kpi-value,
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .plat-mark,
 :root:has(.cfg[open],.upd-modal:target,.upd-result:target,.pick[open],.datepick[open]) .ovgrid{view-transition-name:none}
}
@keyframes tt-overview-out{from{opacity:1}to{opacity:0}}
@keyframes tt-overview-in{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
@keyframes tt-value-out{from{opacity:1;transform:none}to{opacity:0;transform:translateY(-28%)}}
@keyframes tt-value-in{from{opacity:0;transform:translateY(28%)}to{opacity:1;transform:none}}
/* 导航卡和详情分组错峰入场，结束后释放合成层。 */
@keyframes tt-in{from{opacity:.78;transform:translateY(8px)}to{opacity:1;transform:none}}
.navcard,details.grp{animation:tt-in .56s var(--ease-in) backwards}
.navcard:nth-child(2){animation-delay:.05s}.navcard:nth-child(3){animation-delay:.1s}
.navcard:nth-child(4){animation-delay:.15s}
details.grp:nth-of-type(2){animation-delay:.05s}
details.grp:nth-of-type(3){animation-delay:.1s}
details.grp:nth-of-type(n+4){animation-delay:.14s}
.row,.chip,footer a,.crumb a{transition-property:border-color,background-color,color;
 transition-duration:.24s;transition-timing-function:var(--ease)}
.btn,button{transition-property:border-color,background-color,color,transform,opacity;
 transition-duration:.24s;transition-timing-function:var(--ease)}
.btn:active,button:active{transform:translateY(1px)}
@supports (interpolate-size:allow-keywords){
 details.grp{interpolate-size:allow-keywords}
 details.grp::details-content{block-size:0;overflow:hidden;transition:block-size .48s var(--ease),content-visibility .48s var(--ease) allow-discrete}
 details.grp[open]::details-content{block-size:auto}
}
/* 返回上一层：链接从面包屑倒数第二项自动推导，长内容页也始终可见 */
.back{position:fixed;right:20px;bottom:20px;z-index:20;display:inline-flex;align-items:center;gap:8px;
 padding:9px 16px;border-radius:999px;background:var(--fg);color:var(--bg);border:1px solid var(--line);
 font-size:12px;font-weight:500;text-decoration:none;box-shadow:0 4px 16px #0000002e;opacity:.94;
 transition:transform .32s var(--ease),opacity .32s var(--ease)}
.back:hover{opacity:1;transform:translateY(-2px);color:var(--bg)}
.back:active{transform:translateY(0)}
.back .ar{font-size:15px;line-height:1}
@media print{.back{display:none}.workspace-group,.session-row,.subtree,.row,.row.srow{content-visibility:visible!important}.donut-arcs{--tt-sweep:360deg!important}*{animation:none!important;transition:none!important}}
@media(prefers-reduced-motion:reduce){
 *{animation:none!important;transition:none!important}
 .donut-arcs{--tt-sweep:360deg!important}
 ::view-transition-group(*),::view-transition-old(*),::view-transition-new(*){animation:none!important}
}
@media(prefers-color-scheme:dark){:root{
color-scheme:dark;
--bg:#15171A;--fg:#E4E6E8;--panel:#1C1F23;--panel2:#202429;--track:#262A30;
--line:#33383F;--line2:#2B3036;--border:#3A4048;--muted:#A7ACB3;--faint:#838B93;--dim:#666E77;
--accent:#6FC2B4;--accent-d:#9EDBD0;--accent-bg:#1A302D;--accent-fg:#A9DDD4;
--link:#C4CECD;--link-h:#8AD6C8;--rule:#3A4B48;
--neg:#E87777;--neg2:#E26363;--neg-bg:#3A1F1F;--credit:#D9A441;
--warn:#D9A441;--warn-bg:#332A18;--warn-fg:#E3BC72;--ok-bg:#173029;--ok-fg:#7FCFB2;
--part-bg:#262B35;--part-fg:#AAB6CC;--mark:#6B5417;
--p0:#4FCFC2;--p1:#E0AE4B;--p2:#6BA9EE;
--p3:#B292F0;--p4:#E88FB8;--p5:#7CC479;
--pw0-bg:#243337;--pw0-bd:#39595C;--pw0-bar:#419E95;--pw0-hbg:#273E40;--pw0-hbd:#448583;--pt0-bg:#263A3D;--pt0-bd:#3B6264;--pt0-fg:#88D8D0;
--pw1-bg:#31302C;--pw1-bd:#595242;--pw1-bar:#A98640;--pw1-hbg:#3D392E;--pw1-hbd:#8A7549;--pt1-bg:#39362D;--pt1-bd:#635942;--pt1-fg:#E2C387;
--pw2-bg:#27303B;--pw2-bd:#3F5166;--pw2-bar:#5582B5;--pw2-hbg:#2B3847;--pw2-hbd:#527298;--pt2-bg:#2A3543;--pt2-bd:#435870;--pt2-fg:#99C0EC;
--pw3-bg:#2D2E3B;--pw3-bd:#4F4C66;--pw3-bar:#8872B7;--pw3-hbg:#363447;--pw3-hbd:#746799;--pt3-bg:#333243;--pt3-bd:#575171;--pt3-fg:#C5B2ED;
--pw4-bg:#322E36;--pw4-bd:#5B4B5A;--pw4-bar:#AF708E;--pw4-hbg:#3E343E;--pw4-hbd:#8E667E;--pt4-bg:#3A323C;--pt4-bd:#665061;--pt4-fg:#E6B0CA;
--pw5-bg:#263228;--pw5-bd:#3E5841;--pw5-bar:#5E9B5C;--pw5-hbg:#2B3C2E;--pw5-hbd:#558356;--pt5-bg:#29392C;--pt5-bd:#446447;--pt5-fg:#9ED89B;
--bk0-bg:#243B3C;--bk0-fg:#79D5CD;--bk1-bg:#3B3629;--bk1-fg:#E1BE77;--bk2-bg:#293543;--bk2-fg:#8DBAEC;--bk3-bg:#343144;--bk3-fg:#C0AAEE;--bk4-bg:#3D313B;--bk4-fg:#E7A7C5;
--hm1:#324949;--hm2:#426A66;--hm3:#548E86;--hm4:#68B5A8;
--upd-bg:#2A3731;--upd-bd:#41524A;--sw-knob:#E4E6E8;--sw-bar-on:#1E5550;
--mosaic:#363B42;
--shadow:0 1px 2px #00000040,0 2px 8px #00000030;
--shadow-card:0 1px 2px #00000048,0 6px 18px #00000038
}
mark{color:#F5E6B8}}
"""

# 图表样式按页面需要注入：列表 / 检索 / 全文页只带基础 CSS，
# 不会为环形图、热力图或块地图的样式买单。判定只是一次子串扫描，微秒级。
CSS_VIZ = """
.viz{background:linear-gradient(170deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:11px;padding:12px 14px;margin:0 0 16px;box-shadow:var(--shadow-card)}
/* 全局统计页：两张各占整行、内容都挤在左边的卡片并排成左右两栏。
   等高铺满（stretch）：早先用 align-items:start 让各自按内容定高，结果右栏
   换成 7 行日历后比左栏高出一截，上下边框错开，看着就是「没对齐」。 */
.viz2{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:stretch;margin:0 0 16px}
.viz2>.viz{margin-bottom:0;min-width:0;display:flex;flex-direction:column}
.viz2 .donut-row{flex:1;align-items:center}
.viz2 .hmw{flex:1;display:flex;flex-direction:column;justify-content:center;width:100%}
/* 回退必须和定义同在 CSS_VIZ 里：CSS_INDEX 只在首页注入，/stats 页窄屏会漏。 */
@media(max-width:900px){.viz2{grid-template-columns:1fr}}
.viz-hd{display:flex;align-items:baseline;gap:9px;flex-wrap:wrap;margin:0 0 10px}
.viz-hd b{font-size:12.5px;font-weight:600}.viz-hd small{font-size:10.5px;color:var(--faint)}
.viz-hd .fine{margin-left:auto}
.empty{padding:16px;text-align:center;color:var(--faint);font-size:11.5px;background:var(--track);border-radius:6px}
/* 悬浮说明：祖先链路不能有任何 overflow 裁切。.hm 早期写了 overflow-x:auto，
   按 CSS 规范会把 overflow-y 一并算成 auto，气泡上半截被容器直接切掉。 */
[data-tip]{position:relative}
[data-tip]:hover,[data-tip]:focus-visible{z-index:6}
/* 气泡宽度必须 max-content：绝对定位元素的收缩宽度按「包含块宽度 - left」算，
   挂在 19px 的小格子上会被压成两个字一行的竖条（之前误判成容器裁切）。 */
[data-tip]:hover::after,[data-tip]:focus-visible::after{content:attr(data-tip);position:absolute;left:50%;bottom:calc(100% + 6px);
 transform:translateX(-50%);z-index:50;background:var(--fg);color:var(--bg);font-size:10.5px;line-height:1.45;
 padding:5px 8px;border-radius:5px;white-space:pre-line;width:max-content;max-width:250px;min-width:90px;
 box-shadow:var(--shadow);pointer-events:none}
/* 首列 / 末列的格子让气泡贴边，避免横向越出卡片；最上面一行（周一）改为向下弹，
   否则贴顶那一行会顶出卡片上沿。用 nth-of-type 而不是 nth-child：星期标签是
   <b>，不参与 i 的同类计数，7 行与 HM_ROWS 一致。 */
.hm i:nth-of-type(-n+7)::after{left:0;transform:none}
.hm i:nth-last-of-type(-n+7)::after{left:auto;right:0;transform:none}
.hm i:nth-of-type(7n+1)::after{bottom:auto;top:calc(100% + 6px)}
/* 环形图改纯 CSS conic-gradient + 静态径向遮罩：彻底避开 SVG 大圆弧 / stroke-dasharray
   在 Chromium/Skia GPU 光栅化下的弦线三角粘连；扫圈用 @property --tt-sweep 顺时针揭开，
   并把重绘隔离在 84px/112px 的 contain:strict 容器内，不失效整块 .ovgrid。 */
@property --tt-sweep{syntax:"<angle>";inherits:false;initial-value:360deg}
.donut-row{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
.donut-wrap{position:relative;width:112px;height:112px;flex:none;contain:layout style paint;isolation:isolate}
.donut{position:relative;width:112px;height:112px;border-radius:50%;background:var(--track);contain:strict;
 -webkit-mask-image:radial-gradient(closest-side,transparent 62.8%,#000 63.8% 87.7%,transparent 88.7%);
 mask-image:radial-gradient(closest-side,transparent 62.8%,#000 63.8% 87.7%,transparent 88.7%)}
.donut-arcs{position:absolute;inset:0;border-radius:50%;
 -webkit-mask-image:conic-gradient(#000 var(--tt-sweep,360deg),transparent var(--tt-sweep,360deg));
 mask-image:conic-gradient(#000 var(--tt-sweep,360deg),transparent var(--tt-sweep,360deg));
 animation:tt-ring-sweep .62s 0s var(--ease-in) backwards}
@keyframes tt-ring-sweep{from{--tt-sweep:0deg}to{--tt-sweep:360deg}}
.donut-wrap .ctr{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;pointer-events:none}
.donut-wrap .ctr b{font-size:16px;font-weight:600;line-height:1.2;font-variant-numeric:tabular-nums;white-space:nowrap}
.donut-wrap .ctr span{font-size:10px;color:var(--faint)}
.slice{flex:1;min-width:200px}
.slice .sl{display:flex;align-items:center;gap:7px;padding:3px 0;font-size:11.5px;border-bottom:1px solid var(--line2)}
.slice .sl:last-child{border-bottom:0}
.slice .sl i{width:9px;height:9px;border-radius:2px;flex:none}
.slice .sl .g{flex:1;color:var(--muted)}
.slice .sl b{font-weight:500;font-variant-numeric:tabular-nums}
.slice .sl em{font-style:normal;color:var(--faint);font-size:10.5px;min-width:46px;text-align:right;font-variant-numeric:tabular-nums}
.reserve{display:flex;height:14px;border-radius:4px;overflow:hidden;background:var(--track);margin:7px 0 4px}
.reserve .used{background:var(--accent)}
.reserve .retired{background:repeating-linear-gradient(45deg,var(--dim) 0 4px,var(--track) 4px 8px)}
/* 折线图的绘制：polyline 用 clip 从左往右揭开，读起来像笔尖描过一遍；
   面积延后淡入并轻微上浮，两者错开半拍。裁剪只改可见区域，不碰描边几何，
   因此 non-scaling-stroke 的等宽描边在任何缩放下都成立。 */
.spark{width:100%;height:38px;display:block;contain:strict}
.spark polyline{fill:none;stroke:var(--accent);stroke-width:1.6;vector-effect:non-scaling-stroke;
 animation:tt-draw .68s .08s var(--ease-in) backwards}
.spark polygon{fill:var(--accent);opacity:.11;animation:tt-area .58s .18s var(--ease-in) backwards}
/* 空档：没有会话的那几桶沿底部用虚线连过去，与「用量真的掉到 0」区分开。
   dasharray 用 viewBox 单位，不参与描线动画、直接显示。 */
.spark polyline.gap{stroke-dasharray:1.8 1.4;stroke-width:1.3;opacity:.62;animation:none}
/* 描线用 clip 从左往右揭开，不用 dashoffset：non-scaling-stroke 下 Chromium 会
   按屏幕像素解释 dasharray（pathLength 归一化被忽略），一条 330px 的折线会被
   画成「实线 100px → 空 100px → 实线」——这就是之前 Codex 曲线断成两截、
   单平台最后 1/4 没有线的原因。clip 只裁可见区域，描边粗细与缩放无关。 */
@keyframes tt-draw{from{clip-path:inset(0 100% 0 0);opacity:.55}to{clip-path:inset(0 0 0 0);opacity:1}}
@keyframes tt-area{from{opacity:0;transform:translateY(4px)}to{opacity:.11;transform:none}}
/* 首页「按时间」：按月日历，每月一块 7 列（周一→周日）× 6 行的方块阵。
   颜色连续靠内层 <i> 的 opacity（0.10→1.00）：纯色透出白底就是同一种色的
   深浅渐变，两套主题自动跟随，不写死分档色；0 值只留 --track 底。
   放大写在 i 上、气泡挂在外层 div——直接 scale 外层会把气泡一起放大成糊字。
   .pad（月初补位）与 .fut（本月未到）都不显示任何底色或边框，只占位保对齐；
   「有格子但没记录」才是 --track 实底。 */
/* 格子定宽 14px：月历块数（1/2/3 个月）变化时不再把格子撑大或压扁，
   切「今天 / 近 7 天」时仍保持与「全部」完全一致的方块尺寸。 */
.cal{display:flex;gap:14px;margin-top:3px;contain:layout style}
.cal-m{flex:0 0 auto;min-width:0}
.cal-t{display:flex;align-items:baseline;gap:5px;font-size:10px;line-height:1;
 color:var(--faint);margin:0 0 6px;letter-spacing:.04em;white-space:nowrap}
.cal-t em{font-style:normal;margin-left:auto;font-size:9.5px;opacity:.8;
 font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis}
.cal-g{display:grid;grid-template-columns:repeat(7,14px);gap:2.5px}
.cal-c{position:relative;width:14px;height:14px;border-radius:2.5px;background:var(--track)}
.cal-c i{display:block;width:100%;height:100%;border-radius:2.5px;
 background:var(--cal-c,var(--accent));opacity:0;
 transition:transform .12s var(--ease)}
.cal-c:hover i{transform:scale(1.18);box-shadow:0 0 0 1px var(--fg)}
/* 未来日期直接留白：不要细边框，否则月末会多出一片空心格子抢视觉 */
.cal-c.pad,.cal-c.fut{background:transparent}
/* 不在当前时间筛选范围内的日期：棋盘马赛克底，与「范围内无调用」的纯 --track
   及「有调用」的连续色阶明确区分，避免把被筛掉的日期误读成零用量。 */
.cal-c.out{background-color:var(--track);background-image:
 repeating-linear-gradient(45deg,var(--mosaic) 0 2px,transparent 2px 5px)}
@media(max-width:560px){
 .cal{gap:9px}.cal-t{font-size:9px}.cal-g{grid-template-columns:repeat(7,12px);gap:2px}
 .cal-c{width:12px;height:12px}}
"""

CSS_HM = """
/* GitHub 式贡献图：7 行 = 周一..周日，26 列 = 最近 26 周，每格一天。
   第一列 18px 留给星期标签（一 / 三 / 五），其余列 1fr 均分，格子 aspect-ratio:1
   跟着容器长到约 20px。26 周 × 20px + 25 × 4px 间距 + 标签列 ≈ 640px，
   .hmw 就封顶 640px 居中：超宽单栏也不会把格子撑成马赛克。
   行数必须显式声明，否则 grid-auto-flow:column 下每格各占一列、横向冲出卡片。
   align-items:start 让 aspect-ratio 生效（默认 stretch 会把格子拉成横条）。
   容器不能设 overflow：祖先链路上任何 overflow 都会把悬浮气泡裁掉（踩过一次）。 */
.hmw{--hmc:26;--hmg:4px;max-width:640px;margin:0 auto;contain:layout style}
.hm{display:grid;grid-auto-flow:column;grid-template-rows:repeat(7,auto);
 grid-template-columns:18px repeat(var(--hmc),minmax(0,1fr));gap:var(--hmg);align-items:start}
.hm-mon{display:grid;grid-template-columns:18px repeat(var(--hmc),minmax(0,1fr));
 gap:var(--hmg);margin:0 0 5px}
.hm-mon span{grid-row:1;font-size:9.5px;line-height:1.2;color:var(--faint);white-space:nowrap}
.hm b.wk{font-size:9px;font-weight:400;line-height:1;color:var(--faint);
 align-self:center;display:flex;align-items:center;white-space:nowrap}
.hm i{aspect-ratio:1;border-radius:3px;background:var(--track);display:block;
 transition:transform .16s var(--ease-in)}
/* 色阶使用预计算 sRGB 令牌 --hm1..--hm4，避免 182 个格子在运行时反复计算 color-mix；
   也不用 opacity，免得连带把 ::after 悬浮气泡变淡。 */
.hm i.h1{background:var(--hm1)}
.hm i.h2{background:var(--hm2)}
.hm i.h3{background:var(--hm3)}
.hm i.h4{background:var(--hm4)}
/* 预留：若以后改成非整周窗口，补位格仍不占视觉（当前 7 × N 恒整除，不产生） */
.hm i.pad{background:none;pointer-events:none}
.hm i:hover{transform:scale(1.18);box-shadow:0 2px 7px rgba(0,0,0,.18);position:relative;z-index:3}
.hm-lg{display:flex;gap:4px;align-items:center;font-size:10px;color:var(--faint);margin-top:9px}
.hm-lg i{width:10px;height:10px;border-radius:2px;background:var(--track)}
.hm-lg i.l1{background:var(--hm1)}
.hm-lg i.l2{background:var(--hm2)}
.hm-lg i.l3{background:var(--hm3)}
.hm-lg i.l4{background:var(--hm4)}
/* 26 列在 520px 以下会被挤到 14px，缩间距让格子尽量保住 */
@media(max-width:520px){.hmw{--hmg:3px}}
"""

CSS_MAP = """
.map{width:100%;height:auto;display:block;border-radius:6px;background:var(--track)}
.map rect{rx:3;stroke:var(--bg);stroke-width:1.5}
.map a:hover rect,.map a:focus-visible rect{stroke:var(--fg);stroke-width:2}
.map text{fill:var(--fg);font:10px system-ui,sans-serif;pointer-events:none}
.map text.sub{opacity:.72;font-size:9px}
.map-cap{display:flex;gap:12px;flex-wrap:wrap;font-size:10.5px;color:var(--faint);margin-top:8px}
"""

CSS_TREND = """
.chart{position:relative;padding-left:46px;margin:14px 0 6px}
.chart-y{position:absolute;left:0;top:0;bottom:0;width:42px;display:flex;flex-direction:column;justify-content:space-between;
 font-size:10px;color:var(--faint);text-align:right;font-variant-numeric:tabular-nums;padding-bottom:2px}
.trend{position:relative;display:flex;align-items:flex-end;gap:2px;height:172px;border-bottom:1px solid var(--line);contain:layout style paint;
 background:repeating-linear-gradient(to top,transparent 0,transparent 24.6%,var(--line2) 24.6%,var(--line2) 25%)}
.trend a{flex:1;min-width:3px;height:100%;display:flex;flex-direction:column-reverse;justify-content:flex-start;
 text-decoration:none;position:relative;transform-origin:bottom;animation:tt-rise .62s var(--ease-in) backwards}
.trend a i{display:block;width:100%;min-height:0;border-radius:2px 2px 0 0;background:var(--track);
 background:linear-gradient(to top,var(--p0) 0,var(--p0) var(--s0),var(--p1) var(--s0),var(--p1) var(--s1),var(--p2) var(--s1),var(--p2) var(--s2),var(--p3) var(--s2),var(--p3) var(--s3),var(--p4) var(--s3),var(--p4) var(--s4))}
.trend a:hover,.trend a:focus-visible{outline:1px solid var(--accent);outline-offset:1px}
.trend a .mk{position:absolute;top:-3px;left:50%;transform:translateX(-50%);font-size:9px;line-height:1;color:var(--neg2)}
.trend a .mk.c{color:var(--warn-fg)}
.trend .ovl{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
/* 命中率折线在柱子起势之后再描出来，否则两条动画同时起步会互相抢注意力。
   同样用 clip 而不是 dash：这里也有 non-scaling-stroke，dash 会被按屏幕
   像素切段。 */
.trend .ovl polyline{fill:none;stroke:var(--fg);stroke-width:1.2;opacity:.42;
 vector-effect:non-scaling-stroke;animation:tt-draw .92s .26s var(--ease-in) backwards}
@keyframes tt-rise{from{transform:scaleY(.02);opacity:.35}to{transform:scaleY(1);opacity:1}}
"""

# 命中块折叠：只在按调用浏览 / 调用详情这类有块清单的页面注入。
CSS_FOLD = """
/* 折叠行：默认是「一枚安静的胶囊」，展开后才拉出带边框的内容区，
   箭头随之旋转。mini 版贴附在调用行下方，不另起一张卡片。 */
.hitfold{margin:0 0 6px;border-radius:10px}
.hitfold>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:10px;
 width:auto;padding:7px 15px;font-size:11.5px;border:1px solid var(--line);border-radius:999px;
 background:var(--panel2);color:var(--muted);
 transition:background-color .24s var(--ease),border-color .24s var(--ease),color .24s var(--ease)}
.hitfold>summary::-webkit-details-marker{display:none}
.hitfold>summary:before{content:"";width:0;height:0;flex:none;
 border-left:5px solid var(--accent);border-top:4px solid transparent;border-bottom:4px solid transparent;
 transition:transform .34s var(--ease)}
.hitfold[open]>summary:before{transform:rotate(90deg)}
.hitfold>summary .hf-dot{display:none}
.hitfold>summary b{font-weight:600;color:var(--fg)}
.hitfold>summary .hf-n{color:var(--muted);font-variant-numeric:tabular-nums;font-size:10.5px;
 padding:1px 8px;border-radius:999px;background:var(--track)}
.hitfold>summary small{margin-left:4px;color:var(--faint);font-size:10.5px}
.hitfold[open]>summary small{margin-left:auto}
.hitfold>summary:hover{background:var(--accent-bg);border-color:var(--accent);color:var(--accent-fg)}
.hitfold[open]>summary{display:flex;width:100%;padding:9px 13px;
 border-radius:10px 10px 0 0;background:var(--accent-bg);border-color:var(--accent)}
.hitfold .in{padding:8px 10px 2px;background:var(--bg);border:1px solid var(--line);
 border-top:0;border-radius:0 0 10px 10px}
.hitfold.mini{margin:-2px 0 8px}
.hitfold.mini>summary{display:inline-flex;width:auto;padding:4px 12px;border-radius:999px;
 background:var(--track);border-color:transparent;font-size:10.5px}
.hitfold.mini[open]>summary{width:auto;padding:4px 12px;border-radius:999px}
.hitfold.mini>summary:before{border-left-width:4px;border-top-width:3.5px;border-bottom-width:3.5px}
.hitfold.mini[open]>summary{border-radius:999px;background:var(--accent-bg)}
.hitfold.mini .in{display:inline-block;border:0;background:transparent;padding:6px 12px 0;font-size:11px}
@supports (interpolate-size:allow-keywords){
 .hitfold{interpolate-size:allow-keywords}
 .hitfold::details-content{block-size:0;overflow:hidden;
  transition:block-size .4s var(--ease),content-visibility .4s var(--ease) allow-discrete}
 .hitfold[open]::details-content{block-size:auto}
}
"""

# 首页全库画像：只有索引页带这些规则。
CSS_INDEX = """
details.grp{animation:none}
/* 首开时面板平滑入场（切平台由跨文档视图过渡接管）；列表只让首屏可见的前 6 行轻量落位，
   同时给 .session-row 启用 content-visibility:auto 与 paint 隔离（占位高 54px 对齐实高 53.9px），
   既避免切平台首帧同步布局/绘制全部 32 行及 SVG/隐私表单，也消除 60px 占位带来的滚动高度跳变。 */
.hero{
 transition:opacity var(--page-motion-duration) var(--page-motion-ease),
  transform var(--page-motion-duration) var(--page-motion-ease)
}
@starting-style{.hero{opacity:.52;transform:translateY(5px)}}
.session-list>.workspace-group:nth-child(-n+2) .in>.session-row:nth-child(-n+6){
 transition:opacity .48s var(--ease-in),transform .48s var(--ease-in)
}
@starting-style{.session-list>.workspace-group:nth-child(-n+2) .in>.session-row:nth-child(-n+6){opacity:.68;transform:translateY(4px)}}
.session-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:5px;margin-bottom:5px;
 contain:layout style paint;content-visibility:auto;contain-intrinsic-size:auto 54px}
.subtree{contain:layout style}
.session-row>.row{margin:0;border-left-width:3px;
 transition:border-color .16s var(--ease),background-color .16s var(--ease)}
/* 不同平台的会话采用预计算的莫兰迪低饱和底色 + 左侧色条（零 color-mix 运行时开销） */
.session-row[data-src="workbuddy"]{--pc:var(--p0);--pw-bg:var(--pw0-bg);--pw-bd:var(--pw0-bd);--pw-bar:var(--pw0-bar);--pw-hbg:var(--pw0-hbg);--pw-hbd:var(--pw0-hbd)}
.session-row[data-src="zcode"]{--pc:var(--p1);--pw-bg:var(--pw1-bg);--pw-bd:var(--pw1-bd);--pw-bar:var(--pw1-bar);--pw-hbg:var(--pw1-hbg);--pw-hbd:var(--pw1-hbd)}
.session-row[data-src="codex"]{--pc:var(--p2);--pw-bg:var(--pw2-bg);--pw-bd:var(--pw2-bd);--pw-bar:var(--pw2-bar);--pw-hbg:var(--pw2-hbg);--pw-hbd:var(--pw2-hbd)}
.session-row[data-src="dsh"]{--pc:var(--p3);--pw-bg:var(--pw3-bg);--pw-bd:var(--pw3-bd);--pw-bar:var(--pw3-bar);--pw-hbg:var(--pw3-hbg);--pw-hbd:var(--pw3-hbd)}
.session-row[data-src="antigravity"]{--pc:var(--p4);--pw-bg:var(--pw4-bg);--pw-bd:var(--pw4-bd);--pw-bar:var(--pw4-bar);--pw-hbg:var(--pw4-hbg);--pw-hbd:var(--pw4-hbd)}
.session-row[data-src="opencode"]{--pc:var(--p5);--pw-bg:var(--pw5-bg);--pw-bd:var(--pw5-bd);--pw-bar:var(--pw5-bar);--pw-hbg:var(--pw5-hbg);--pw-hbd:var(--pw5-hbd)}
.session-row[data-src]>.row{background:var(--pw-bg,var(--panel2));border-color:var(--pw-bd,var(--line));border-left-color:var(--pw-bar,var(--border))}
.session-row[data-src]>.row:hover{background:var(--pw-hbg,var(--panel));border-color:var(--pw-hbd,var(--accent));border-left-color:var(--pc);box-shadow:none}
.session-row[data-src]>.row.subagent{border-left-style:dashed}
.privacy-form{margin:0;align-self:center}
.privacy-toggle{display:inline-flex;align-items:center;gap:5px;padding:4px 7px;border:1px solid var(--line);
 border-radius:6px;background:var(--bg);color:var(--muted);font:inherit;font-size:11px;cursor:pointer;white-space:nowrap}
.privacy-toggle:hover,.privacy-toggle:focus-visible{border-color:var(--accent);color:var(--fg)}
.privacy-toggle i{display:grid;place-items:center;width:13px;height:13px;border:1px solid var(--dim);border-radius:3px;font-style:normal}
.privacy-toggle[aria-checked=true]{border-color:var(--accent);color:var(--accent-fg);background:var(--accent-bg)}
.privacy-toggle[aria-checked=true] i{border-color:currentColor}
.privacy-toggle[aria-checked=true] i:after{content:"✓"}
.workspace-group{position:relative}
.workspace-group .row{content-visibility:visible}
.workspace-group>form{position:absolute;z-index:1;top:4px;right:8px}
.workspace-group>details.grp>summary{padding-right:126px;overflow-wrap:anywhere}
.ws-privacy{margin:4px 0 8px;font-size:12px;color:var(--dim)}
.ws-privacy>summary{cursor:pointer}
.ws-privacy>div{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:6px}
.ws-privacy code{overflow-wrap:anywhere}
.ws-privacy form{flex:none}
@media(max-width:480px){.session-row{grid-template-columns:minmax(0,1fr);gap:3px}.session-row>form{justify-self:end}}
/* 首页概览：暖燕麦外层托盘承托两块独立莫兰迪内卡——上层暖宣纸 KPI 数字带、
   下层暖石全库画像，中间留出 10px 呼吸槽并各带细边框与柔影，彻底告别生硬直拼感。 */
.hero{position:relative;background:var(--track);
 border:1px solid var(--line);border-radius:16px;margin:0 0 20px;padding:10px;box-shadow:var(--shadow-card)}
.hero:before{content:"";position:absolute;left:12px;right:12px;top:0;height:2px;border-radius:0 0 2px 2px;
 background:linear-gradient(90deg,var(--p0),var(--p1),var(--p2),var(--p3),var(--p4),var(--p5));opacity:.65}
.hero .kpi{display:grid;grid-template-columns:var(--kcols,repeat(6,minmax(0,1fr)));gap:0;margin:0 0 10px;
 background:var(--panel2);border:1px solid var(--line);border-radius:11px;
 box-shadow:inset 0 1px 0 rgba(255,255,255,.75),0 1px 2px rgba(44,42,38,.045);padding:15px 4px 16px}
.hero .kpi>div{background:transparent;border:0;border-right:1px solid var(--line2);
 border-radius:0;min-width:0;padding:4px 12px;box-shadow:none;
 align-items:center;text-align:center;gap:6px}
.hero .kpi>div:last-child{border-right:0}
.hero .kpi b{font-size:22px;font-weight:600;letter-spacing:-.025em;line-height:1.3;color:var(--fg)}
.hero .kpi .kpi-value{width:max-content;max-width:100%}
.hero .kpi span{font-size:12.5px;line-height:1.4;letter-spacing:.015em;
 color:var(--muted);font-weight:500}
.hero .viz{background:var(--panel);border:1px solid var(--line2);
 border-radius:11px;box-shadow:inset 0 1px 0 rgba(255,255,255,.55);margin:0;padding:16px 18px 18px}
@media(prefers-color-scheme:dark){
 .hero{background:var(--panel)}
 .hero .kpi{background:var(--panel2);border-color:var(--line);box-shadow:inset 0 1px 0 rgba(255,255,255,.04),0 1px 2px #00000040}
 .hero .viz{background:var(--bg);border-color:var(--line2);box-shadow:none}}
.hero .viz-hd{margin-bottom:14px}
.hero .viz-hd b{font-size:12px;font-weight:600;letter-spacing:.02em}
/* 三列按 0.9 / 1.3 / 0.95 分：中间那条折线一天一个点，66 天要画得开，
   平分三列时一天只有 4px，折线和悬停热区都会挤在一起 */
.ovgrid{display:grid;grid-template-columns:.98fr 1.26fr .91fr;gap:0}
.ovcell{min-width:0;padding:0 18px;border-right:1px solid var(--line2);display:flex;flex-direction:column}
.ovcell:first-child{padding-left:0}
.ovcell:last-child{border-right:0;padding-right:0}
/* 三列内容区等高对齐：环图纵向居中，月历底栏与右侧工作区摘要卡片底边齐平 */
.ovbody{flex:1;display:flex;flex-direction:column;min-width:0;min-height:0}
.ovt{display:flex;align-items:center;gap:6px;font-size:10.5px;font-weight:600;
 letter-spacing:.06em;color:var(--faint);margin-bottom:12px}
.ovt:before{content:"";width:5px;height:5px;border-radius:50%;background:var(--accent);opacity:.75;flex:none}
.ovgrid .donut-row{gap:10px;flex:1;align-items:center;flex-wrap:nowrap}
.ovgrid .donut-wrap,.ovgrid .donut{width:84px;height:84px}
/* 扫圈与概览淡入同拍起步（.08s）并在 .64s 同步收尾，缓动均衡、全程细腻可见 */
.ovgrid .donut-arcs{animation-duration:.56s;animation-delay:.08s;animation-timing-function:var(--ease-in)}
.ovgrid .donut-wrap .ctr b{font-size:13px}
.ovgrid .slice{min-width:0;flex:1}
.ovgrid .sl{font-size:10.5px;padding:3.5px 0;gap:6px}
.ovgrid .sl .g{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ovgrid .sl b{white-space:nowrap}
.ovgrid .sl em{min-width:34px}
/* 说明紧跟月历底部，与右侧摘要卡底边对齐 */
.ovaxis{display:flex;justify-content:space-between;gap:2px 10px;flex-wrap:wrap;
 font-size:10px;color:var(--faint);margin-top:auto;padding-top:6px}
.ovaxis span{white-space:nowrap}
.wsrow{display:grid;grid-template-columns:minmax(80px,1fr) 72px 28px;gap:7px;align-items:center;font-size:10.5px;padding:2px 0}
.wsrow.top{font-weight:600;color:var(--fg);margin-top:3px}
.wsrow.sub{color:var(--muted);padding-left:9px}
.wsname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wsbar{height:6px;background:var(--track);border-radius:3px;overflow:hidden}
.wsbar i{display:block;height:100%;background:var(--accent);opacity:.72}
.wsrow.top .wsbar i{opacity:1}
.wsn{text-align:right;color:var(--faint);font-variant-numeric:tabular-nums}
/* 递归关系收起时是三行树状摘要：parent 目录 → 工作区 → 会话，逐层右移，
   展开才铺开完整递归树；箭头旋转与 hover 沿用全站缓动。 */
.wsfold{flex:1;display:flex;flex-direction:column}
.wsfold>summary{list-style:none;cursor:pointer;display:flex;align-items:flex-start;gap:8px;
 padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--panel2);
 font-size:10.5px;color:var(--muted);
 transition:border-color .28s var(--ease),background-color .28s var(--ease),color .28s var(--ease)}
.wsfold:not([open])>summary{flex:1;align-items:stretch}
.wsfold:not([open]) .wsmain{display:flex;flex-direction:column}
.wsfold:not([open]) .wsdist{margin-top:auto}
.wsfold>summary::-webkit-details-marker{display:none}
.wsfold>summary:before{content:"";flex:none;width:0;height:0;margin-top:4px;
 border-left:5px solid var(--faint);
 border-top:4px solid transparent;border-bottom:4px solid transparent;transition:transform .28s var(--ease)}
.wsfold[open]>summary:before{transform:rotate(90deg)}
.wsfold>summary:hover{border-color:var(--accent);color:var(--fg)}
.wsfold-h{margin-left:auto;margin-top:3px;color:var(--faint);font-size:10px}
.wsfold[open] .wsfold-h{font-size:0}
.wsfold[open] .wsfold-h:after{content:"收起";font-size:10px}
/* summary 里三行统计 + 按 parent 目录的会话分布带；展开后色带让位给完整树。
   段宽直接由 flex 比例给出（= 会话数），不写死高度；色深按排名递减，跟月历
   的单色连续明度是同一套语言。hover 只加描边，不用 transform —— 元素自带
   [data-tip] 气泡，缩放会把气泡一起拉糊（旧 .hcell 踩过这个坑）。 */
.wsmain{flex:1;min-width:0;display:block}
.wsdist{display:block;margin-top:9px;padding-top:8px;border-top:1px solid var(--line2)}
.wsdist-h{display:block;font-size:9px;letter-spacing:.04em;color:var(--faint);margin-bottom:6px}
.wsband{display:flex;gap:2px;height:9px;width:100%}
.wsband i{display:block;min-width:2px;border-radius:2px;
 transition:outline-color .12s var(--ease)}
.wsband i:hover{outline:1px solid var(--fg);outline-offset:1px}
.wsband i.rest{background:var(--track);box-shadow:inset 0 0 0 1px var(--line)}
.wsfold[open] .wsdist{display:none}
/* 连接符用等宽字体固定宽度，三行的数字才各自对齐成一条竖线 */
.wstree{display:flex;flex-direction:column;gap:3px;line-height:1.3;min-width:0}
.wsl{display:block;white-space:nowrap;font-variant-numeric:tabular-nums}
.wsl i{font-style:normal;display:inline-block;color:var(--dim);
 font-family:ui-monospace,SFMono-Regular,Consolas,monospace}
.wsl.l0 i{width:0}.wsl.l1 i{width:24px}.wsl.l2 i{width:48px}
.wsl b{font-weight:600;color:var(--fg)}
.wsfold .in{padding-top:9px}
.wsrow.more{color:var(--faint);padding-left:9px;font-size:10px}
/* 首页工具条：文字导航（细分隔）+ 右侧排序分段控件 + 元信息，一条横带三个分区。
   取代原先两行大小不一的 pill 按钮堆，与下方会话列表用一条细线分开。 */
.toolbar{display:flex;align-items:center;gap:16px;flex-wrap:wrap;
 padding:2px 2px 12px;margin:0 0 14px;border-bottom:1px solid var(--line2)}
/* 导航入口做成轻质感小按钮：浅底 + 细边框 + 柔影 + 线性小图标，
   不再是透明纯文字；hover 轻上浮并浮出墨青描边。 */
.tb-nav{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.tb-nav a{display:inline-flex;align-items:center;gap:5px;padding:5px 11px;
 font-size:11.5px;color:var(--muted);text-decoration:none;border:1px solid var(--line);
 border-radius:8px;background:var(--panel2);box-shadow:var(--shadow);
 transition:color .22s var(--ease),background-color .22s var(--ease),
  border-color .22s var(--ease),transform .22s var(--ease)}
.tb-nav a svg{width:13px;height:13px;flex:none;color:var(--faint);
 transition:color .22s var(--ease)}
.tb-nav a:hover{color:var(--accent-d);background:var(--accent-bg);
 border-color:var(--accent);transform:translateY(-1px)}
.tb-nav a:hover svg{color:var(--accent-d)}
/* 外链（同机用量监视）：只在对端探测通过时才出现，颜色比站内导航轻一点 */
.tb-nav a.tb-ext{color:var(--link)}
.tb-ext:hover{color:var(--link-h)}
.tb-sort{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-left:auto}
.tb-lab{font-size:10.5px;letter-spacing:.06em;color:var(--faint)}
.tb-seg{display:inline-flex;background:var(--track);border-radius:999px;padding:2px}
.tb-seg a{padding:4px 13px;border-radius:999px;font-size:11px;color:var(--muted);
 text-decoration:none;transition:background-color .28s var(--ease),color .28s var(--ease)}
.tb-seg a:hover{color:var(--link-h)}
.tb-seg a.on{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.tb-clear{font-size:11px;color:var(--muted);text-decoration:none;padding:4px 11px;
 border:1px solid var(--line);border-radius:999px}
.tb-clear:hover{color:var(--link-h);border-color:var(--accent)}
.tb-meta{font-size:10.5px;color:var(--faint);white-space:nowrap}
@media(max-width:900px){
 .hero .kpi{grid-template-columns:repeat(3,1fr)}
 .hero .kpi>div:nth-child(3){border-right:0}
 .hero .kpi>div:nth-child(-n+3){border-bottom:1px solid var(--line2);padding-bottom:10px;margin-bottom:8px}
 .ovgrid{grid-template-columns:1fr}
 .ovcell{border-right:0;border-top:1px solid var(--line2);padding:14px 0 0;margin-top:14px}
 .ovcell:first-child{border-top:0;margin-top:0;padding-top:0}
 .tb-sort{margin-left:0}.tb-meta{display:none}
}
/* 置于 900px 规则之后：窄屏首页 hero 降到 2 列，长 token 数字不被裁切 */
@media(max-width:640px){
 .hero .kpi{grid-template-columns:repeat(2,minmax(0,1fr))}
 .hero .kpi>div:nth-child(3){border-right:1px solid var(--line2)}
 .hero .kpi>div:nth-child(2n){border-right:0}
 .hero .kpi>div:nth-child(-n+3){border-bottom:1px solid var(--line2)}
 .hero .kpi>div:nth-child(n+4){border-bottom:0;padding-bottom:2px;margin-bottom:0}
}
"""

# 会话页入口卡片与分段控件：只在有 navgrid 的页面注入。
CSS_NAV = """
.task-nav{display:flex;flex-wrap:wrap;gap:7px;margin:14px 0}
.task-nav a{padding:7px 14px;border:1px solid var(--line);border-radius:20px;font-size:12px;text-decoration:none;background:var(--panel)}
.task-nav a[aria-current],.task-nav a:hover{color:var(--accent-fg);background:var(--accent-bg);border-color:var(--rule)}
.handoff{font-size:13px;overflow-wrap:anywhere}
.cost-check{margin:12px 0}
.cost-value{white-space:nowrap}
.period-form,.period-dates{display:flex;flex-wrap:wrap;align-items:end;gap:10px;margin:12px 0}
.period-form label{display:grid;gap:4px;flex:1;min-width:135px;max-width:220px;font-size:12px;color:var(--muted)}
.period-form input,.period-form select{font:inherit;background:var(--panel);color:var(--fg);border:1px solid var(--border);border-radius:7px;padding:7px;width:100%;min-width:0}
.period-form button{background:var(--accent);color:var(--bg);padding:8px 14px}
.period-form a{align-self:flex-end;padding:8px 0}
.period-dates>div{flex:1;min-width:min(230px,100%);padding:12px 16px;border-radius:10px;background:var(--track)}
.period-dates>div+div{background:var(--accent-bg);color:var(--accent-fg)}
.period-dates b{display:block;margin-top:3px;font-size:14px}
.period-table{width:100%;border-collapse:collapse;table-layout:fixed;font-size:13px;font-variant-numeric:tabular-nums;background:var(--panel)}
.period-table th,.period-table td{text-align:right;padding:10px 14px;border-bottom:1px solid var(--line2);overflow-wrap:anywhere}
.period-table th:first-child{width:31%;text-align:left;font-weight:500}
.period-table td:nth-child(3){color:var(--accent-fg);font-weight:600}
@media(max-width:620px){.period-table{font-size:11px}.period-table th,.period-table td{padding:9px 4px}.period-table th:first-child{width:28%}}
@media(max-width:390px){.task-nav{display:grid;grid-template-columns:1fr 1fr;text-align:center}}
.cost-title{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px;margin-bottom:8px}
.cost-title strong{font-size:15px}
.cost-title span{font-size:13px;font-variant-numeric:tabular-nums;color:var(--accent-fg)}
.cost-check p{line-height:1.6;margin:10px 0;color:var(--muted)}
.cost-advice{padding:9px 12px;background:var(--accent-bg);color:var(--accent-fg);border-radius:8px;line-height:1.6}
.focus-step,.sheet-copy,.proof-list{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;min-width:0}
.focus-step{background:var(--accent-bg);border-color:var(--rule);color:var(--accent-fg)}
.focus-step strong{font-size:17px;display:inline-block;margin-top:6px;margin-right:10px;line-height:1.55}
.sheet-main{display:grid;grid-template-columns:1.35fr 1fr;align-items:start;gap:16px;margin:16px 0}
.proof-list h2{font-size:14px;margin:0 0 4px;font-weight:600}
.proof-list section+section{margin-top:20px}
.proof-list h2:before{content:"";display:inline-block;background:var(--accent);height:10px;width:4px;margin-right:7px;border-radius:2px}
.proof-failed h2:before{background:var(--neg2)}
.proof-pending h2:before{background:var(--warn)}
.proof-row{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:5px;padding:8px 0}
.proof-row b{font-weight:500}
.proof-row small{display:block;margin-top:3px;color:var(--muted);font-size:11px}
.proof-refs{font-size:11px;color:var(--faint);line-height:2.15}
.proof-refs a{background:var(--panel2);color:var(--accent-fg);border:1px solid var(--line);padding:2px 5px;border-radius:6px;white-space:nowrap;text-decoration:none}
.proof-refs a:hover{border-color:var(--accent)}
.sheet-copy label{font-weight:600;font-size:14px}
.sheet-copy p{font-size:12px;color:var(--muted);line-height:1.6;margin:8px 0 12px}
.sheet-copy textarea{display:block;width:100%;box-sizing:border-box;resize:vertical;min-height:140px;background:var(--bg);color:var(--fg);font:12px/1.7 monospace;border:1px solid var(--line);padding:12px;border-radius:9px}
.sheet-copy textarea:focus{outline:2px solid var(--accent);outline-offset:2px}
@media(max-width:760px){.sheet-main{grid-template-columns:1fr}.sheet-copy,.proof-list,.focus-step{padding:13px}.task-nav a{padding:6px 11px}}
/* 入口卡片：无边框、柔和渐变底，只靠左侧分类色细条区分，hover 时色条展开。 */
.navgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0 10px}
.share-panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;font-size:13px}
.share-panel>summary{padding:10px 14px;cursor:pointer;color:var(--accent-fg);font-weight:600}
.share-panel>div{padding:2px 14px 16px;max-width:828px;margin:auto;color:var(--muted)}
.share-panel svg{display:block;width:100%;height:auto}
.navcard{position:relative;display:flex;flex-direction:column;gap:4px;padding:14px 16px 13px;
 border:1px solid var(--line2);border-radius:12px;background:linear-gradient(150deg,var(--panel2),var(--panel));box-shadow:var(--shadow);
 text-decoration:none;color:var(--fg);overflow:hidden;
 transition:transform .3s var(--ease),box-shadow .3s var(--ease)}
.navcard:before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;border-radius:2px;
 background:var(--nc,var(--accent));opacity:.85;transform:scaleY(.52);transform-origin:center;
 transition:transform .34s var(--ease),opacity .34s var(--ease)}
.navcard:hover{transform:translateY(-2px);box-shadow:var(--shadow-card);border-color:var(--line)}
.navcard:hover:before{transform:scaleY(1);opacity:1}
.navcard b{font-size:12px;font-weight:600;letter-spacing:.01em}
.navcard span{font-size:10.5px;color:var(--muted);line-height:1.45}
.navcard i{position:absolute;right:14px;top:12px;font-style:normal;font-size:13px;
 color:var(--faint);opacity:.5;transition:transform .3s var(--ease),opacity .3s var(--ease),color .3s var(--ease)}
.navcard:hover i{transform:translate(2px,-2px);opacity:1;color:var(--link-h)}
/* 轮来源筛选：胶囊链接组，只在会话页按轮浏览出现 */
.tkfilter{display:flex;gap:6px;flex-wrap:wrap;margin:14px 0 8px}
.tkfilter a{padding:4px 12px;border-radius:999px;font-size:11px;color:var(--muted);
 text-decoration:none;background:var(--track);
 transition:background-color .28s var(--ease),color .28s var(--ease)}
.tkfilter a:hover{color:var(--link-h)}
.tkfilter a.on{background:var(--accent);color:var(--bg);font-weight:600}
.segrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0 4px;padding-bottom:10px;border-bottom:1px solid var(--line2)}
.seg{display:inline-flex;background:var(--track);border-radius:999px;padding:3px}
.seg a{padding:5px 15px;border-radius:999px;font-size:11.5px; color:var(--muted);text-decoration:none;
 transition:background-color .28s var(--ease),color .28s var(--ease)}
.seg a:hover{color:var(--link-h)}
.seg a.on{background:var(--bg);color:var(--fg);font-weight:600;box-shadow:var(--shadow)}
.seglink{margin-left:auto;font-size:11px;color:var(--faint);text-decoration:none}
.seglink:hover{color:var(--link-h)}
@media(max-width:820px){.navgrid{grid-template-columns:repeat(2,1fr)}}
"""


_CSS_MIN = {}


def _squeeze_css(css):
    """去掉注释、把连续空白折成一个空格。

    只动字符串之外的内容：选择器、声明、@media 的空格一个不改，因此不会
    破坏 `content:"…"`、`calc(100% - 1px)` 这类需要精确空白的写法。
    样式片段在进程内只有几种组合，压缩结果按原串缓存，运行期只多一次字典查找。
    """
    hit = _CSS_MIN.get(css)
    if hit is not None:
        return hit
    out, i, n = [], 0, len(css)
    quote = ""
    while i < n:
        c = css[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(css[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "\"'":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and css[i + 1] == "*":
            j = css.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in " \t\r\n":
            j = i
            while j < n and css[j] in " \t\r\n":
                j += 1
            out.append(" ")
            i = j
            continue
        out.append(c)
        i += 1
    res = "".join(out).replace("; }", "}").replace(";} ", "}").replace(";} ", "}")
    res = res.replace("} ", "}")
    _CSS_MIN[css] = res
    return res


# 骨架样式：只在真的要等的时候出现。
# ① opacity 从 0 起、延迟 140ms 才淡入 —— 20~100ms 的会话根本看不到它，
#    不会出现「闪一下白屏」；
# ② 唯一动的东西是进度条的 transform:scaleX()，走合成层，不触发布局与重绘
#    （不用 width / background-position，也不给 will-change，避免常驻显存）；
# ③ contain:strict 把骨架与正文的重排范围隔开，正文流式到达不带动骨架；
# ④ 撤场用 0.14s 的 opacity→0 + visibility:hidden，动画结束即释放合成层，
#    比 display:none 少一次硬切。
BOOT_CSS = (
    "@view-transition{navigation:none}"
    "#ttboot{position:fixed;inset:0;z-index:99;display:grid;place-items:center;"
    "font:14px/1.65 system-ui,-apple-system,\"Noto Sans CJK SC\",sans-serif;"
    "background:var(--bg,#F4F3EF);color:var(--fg,#2C2C2A);contain:strict;opacity:0;"
    "animation:ttboot-in .18s var(--ease,cubic-bezier(.22,.68,.24,1)) .14s both}"
    "#ttboot.now{opacity:1;animation:none}"
    "#ttboot .bx{box-sizing:border-box;display:flex;flex-direction:column;gap:14px;align-items:center;"
    "width:min(76vw,360px);padding:26px 28px;border-radius:12px;"
    "background:var(--panel,#FAF9F6);border:1px solid var(--line,#DFDDD5);"
    "box-shadow:var(--shadow,0 1px 2px #0000000a,0 2px 8px #00000008)}"
    "#ttboot .bd{display:flex;align-items:center;gap:8px;font-size:15px;"
    "font-weight:600;letter-spacing:.01em;color:var(--fg,#2C2C2A)}"
    "#ttboot .dot{width:8px;height:8px;border-radius:50%;background:var(--accent,#2E7D74);"
    "animation:ttboot-dot 1.2s var(--ease-in,cubic-bezier(.4,0,.2,1)) infinite}"
    "#ttboot .bar{position:relative;width:100%;height:3px;border-radius:3px;"
    "background:var(--track,#F1EFE8);overflow:hidden}"
    "#ttboot .bar i{position:absolute;inset:0;background:var(--accent,#2E7D74);"
    "transform-origin:0 50%;animation:ttboot-run 1.1s var(--ease-in,cubic-bezier(.4,0,.2,1)) infinite}"
    "#ttboot .tx{font-size:12px;line-height:1.65;color:var(--muted,#5F5E5A);text-align:center}"
    "#ttboot .k{font-family:ui-monospace,monospace;color:var(--fg,#2C2C2A)}"
    "@keyframes ttboot-in{from{opacity:0}to{opacity:1}}"
    "@keyframes ttboot-dot{0%,100%{opacity:.35;transform:scale(.85)}"
    "50%{opacity:1;transform:scale(1.15)}}"
    "@keyframes ttboot-run{0%{transform:translateX(-30%) scaleX(.18)}"
    "55%{transform:translateX(35%) scaleX(.55)}"
    "100%{transform:translateX(105%) scaleX(.25);opacity:.4}}"
    "@keyframes ttboot-out{to{opacity:0;visibility:hidden}}"
    "@keyframes ttboot-done{from{transform:translateX(0) scaleX(.62);opacity:1}"
    "to{transform:translateX(0) scaleX(1);opacity:1}}"
    "@keyframes ttboot-bx-out{to{opacity:0;transform:translateY(-12px) scale(.97)}}"
    "@keyframes ttboot-hd-in{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}"
    "@keyframes ttboot-pg-in{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}"
    "@media(prefers-color-scheme:dark){#ttboot{background:var(--bg,#15171A);color:var(--fg,#E4E6E8)}"
    "#ttboot .bx{background:var(--panel,#1C1F23);border-color:var(--line,#33383F);"
    "box-shadow:var(--shadow,0 1px 2px #00000040,0 2px 8px #00000030)}"
    "#ttboot .bd,#ttboot .k{color:var(--fg,#E4E6E8)}#ttboot .tx{color:var(--muted,#A7ACB3)}"
    "#ttboot .bar{background:var(--track,#262A30)}#ttboot .dot,#ttboot .bar i{background:var(--accent,#6FC2B4)}}"
    "@media(prefers-reduced-motion:reduce){#ttboot{animation:ttboot-in .12s both}"
    "#ttboot.now{animation:none;opacity:1}"
    "#ttboot .bar i{animation:none;transform:scaleX(.45)}"
    "#ttboot .dot{animation:none;opacity:1}}")


CSS_PERF = """
.perf-msg{display:flex;align-items:flex-start;gap:9px;padding:11px 14px;border-radius:10px;margin:0 0 16px;font-size:13px;line-height:1.55;border:1px solid var(--border)}
.perf-msg svg{flex:none;margin-top:2px}
.perf-msg.ok{background:var(--ok-bg);color:var(--ok-fg);border-color:var(--rule)}
.perf-msg.err{background:var(--neg-bg);color:var(--neg);border-color:var(--neg2)}
.perf-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:0 0 18px}
@media(max-width:780px){.perf-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.perf-kpi{background:var(--panel2);box-shadow:var(--shadow);border:1px solid var(--line);border-radius:11px;padding:12px 14px;display:flex;flex-direction:column;gap:4px}
.perf-kpi-top{display:flex;align-items:center;justify-content:space-between;gap:8px}
.perf-kpi .kl{font-size:11.5px;color:var(--faint);font-weight:500}
.perf-kpi .ki{width:24px;height:24px;border-radius:7px;display:inline-flex;align-items:center;justify-content:center;
 background:var(--track);color:var(--muted);flex:none}
.perf-kpi.is-ok .ki{background:var(--ok-bg);color:var(--ok-fg)}
.perf-kpi.is-accent .ki{background:var(--accent-bg);color:var(--accent-d)}
.perf-kpi .kv{font-size:15px;font-weight:600;color:var(--fg);font-variant-numeric:tabular-nums;word-break:break-word;line-height:1.3}
.perf-kpi .ks{font-size:11.5px;color:var(--muted);line-height:1.45}
.perf-form{margin:0}
.perf-sec{background:var(--panel2);border:1px solid var(--line);border-radius:13px;margin:0 0 16px;box-shadow:var(--shadow-card);overflow:hidden}
.perf-sec-mem{border-top:3px solid var(--ok-fg)}
.perf-sec-disk{border-top:3px solid var(--accent)}
.perf-sec-hd{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
 padding:14px 18px;background:var(--panel);border-bottom:1px solid var(--line2)}
.perf-sec-title{display:flex;align-items:center;gap:10px;min-width:0}
.perf-ic{width:32px;height:32px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;flex:none;
 background:var(--track);color:var(--muted)}
.perf-sec-mem .perf-ic{background:var(--ok-bg);color:var(--ok-fg)}
.perf-sec-disk .perf-ic{background:var(--accent-bg);color:var(--accent-d)}
.perf-sec-hd h2{margin:0;padding:0;border:0;font-size:15px;font-weight:600;color:var(--fg);line-height:1.3}
.perf-sec-sub{font-size:12px;color:var(--muted);margin-top:2px;line-height:1.45}
.perf-sec-bd{padding:16px 18px}
.perf-pill{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:500;white-space:nowrap}
.perf-pill.ok{background:var(--ok-bg);color:var(--ok-fg)}
.perf-pill.disk{background:var(--accent-bg);color:var(--accent-fg)}
.perf-pill.off{background:var(--track);color:var(--muted)}
.perf-toggle-row{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:13px 15px;
 background:var(--panel);border:1px solid var(--line2);border-radius:10px;cursor:pointer;
 transition:border-color .16s var(--ease),background-color .16s var(--ease)}
.perf-toggle-row:hover{border-color:var(--accent)}
.perf-toggle-copy{min-width:0;flex:1}
.perf-toggle-copy b{display:inline-flex;align-items:center;gap:7px;font-size:13.5px;color:var(--fg);line-height:1.4}
.perf-toggle-copy small{display:block;font-size:12px;color:var(--muted);margin-top:3px;line-height:1.55}
.perf-sw{position:relative;flex:none;display:inline-flex;align-items:center}
.perf-sw input{position:absolute;opacity:0;width:38px;height:22px;margin:0;cursor:pointer}
.perf-sw-track{position:relative;display:inline-block;width:38px;height:22px;border-radius:6px;
 background:var(--track);border:1px solid var(--border);box-shadow:inset 0 1px 2px rgba(0,0,0,.07);
 transition:background-color .2s var(--ease),border-color .2s var(--ease)}
.perf-sw-track i{position:absolute;left:2px;top:2px;width:16px;height:16px;border-radius:4px;
 background:var(--sw-knob);border:1px solid var(--border);box-shadow:0 1px 2px rgba(0,0,0,.14);
 transition:transform .2s var(--ease),border-color .2s var(--ease)}
.perf-sw-track i::after{content:"";position:absolute;left:50%;top:3px;bottom:3px;width:2px;
 transform:translateX(-50%);border-radius:1px;background:var(--faint);transition:background-color .2s var(--ease)}
.perf-sw input:checked+.perf-sw-track{background:var(--accent);border-color:var(--accent)}
.perf-sw input:checked+.perf-sw-track i{transform:translateX(16px);border-color:transparent}
.perf-sw input:checked+.perf-sw-track i::after{background:var(--sw-bar-on)}
.perf-sw input:focus-visible+.perf-sw-track{box-shadow:0 0 0 3px var(--accent-bg)}
.perf-sw input:disabled+.perf-sw-track{opacity:.5;cursor:not-allowed}
.perf-builtin{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:12px}
@media(max-width:720px){.perf-builtin{grid-template-columns:1fr}}
.perf-bi{display:flex;align-items:flex-start;gap:9px;padding:10px 12px;border-radius:9px;
 background:var(--bg);border:1px dashed var(--line)}
.perf-bi svg{flex:none;color:var(--ok-fg);margin-top:2px}
.perf-bi b{display:block;font-size:12.5px;color:var(--fg);line-height:1.35}
.perf-bi span{display:block;font-size:11.5px;color:var(--muted);margin-top:2px;line-height:1.5}
.perf-disk-sub{margin-top:14px;padding:14px 0 0 16px;border-left:2px solid var(--accent);display:flex;flex-direction:column;gap:16px;
 transition:border-color .18s var(--ease)}
.perf-disk-sub>div{transition:opacity .18s var(--ease),filter .18s var(--ease)}
/* 总开关关闭时，下方配置整体锁定为灰：不随 hover / 聚焦恢复，鼠标点不到也调不了；
   勾选开关后由 :has 在同一页内即时解锁（零脚本），表单值仍随提交原样保留。 */
.perf-sec-disk:has(#cache-enabled:not(:checked)) .perf-disk-sub{border-left-color:var(--line);cursor:not-allowed}
.perf-sec-disk:has(#cache-enabled:not(:checked)) .perf-disk-sub>div{opacity:.42;filter:grayscale(1);pointer-events:none;user-select:none}
.perf-sec-disk:has(#cache-enabled:not(:checked)) .perf-disk-sub::before{content:"开启上方「启用磁盘索引缓存」后才可配置以下选项";
 display:block;margin:-4px 0 -6px;font-size:11.5px;color:var(--faint)}
.perf-step-hd{display:flex;align-items:center;gap:8px;margin:0 0 8px}
.perf-step-n{width:20px;height:20px;border-radius:6px;background:var(--track);color:var(--muted);
 font-size:11px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;flex:none;
 font-variant-numeric:tabular-nums}
.perf-lab{display:block;font-size:13px;font-weight:600;color:var(--fg);margin:0}
.perf-input{width:100%;padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--fg);
 font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.perf-input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-bg)}
.perf-hint{font-size:11.5px;color:var(--faint);margin-top:6px;line-height:1.55}
.perf-hint code{font-family:ui-monospace,monospace;font-size:11px;background:var(--track);color:var(--accent-d);padding:0 4px;border-radius:3px}
.perf-radios,.perf-subchks{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
@media(max-width:780px){.perf-radios,.perf-subchks{grid-template-columns:1fr}}
.perf-radio,.perf-subchk{display:flex;align-items:flex-start;gap:9px;padding:11px 12px;border:1px solid var(--border);
 border-radius:10px;background:var(--bg);cursor:pointer;font-size:12.5px;line-height:1.5;color:var(--fg);
 transition:border-color .16s var(--ease),background-color .16s var(--ease),box-shadow .16s var(--ease)}
.perf-radio:hover,.perf-subchk:hover{border-color:var(--accent)}
.perf-radio:has(input:checked),.perf-subchk:has(input:checked){border-color:var(--accent);background:var(--accent-bg)}
.perf-radio input,.perf-subchk input{margin-top:3px;accent-color:var(--accent);flex:none}
.perf-opt-body{min-width:0;flex:1}
.perf-opt-top{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:3px}
.perf-radio b,.perf-subchk b{font-size:13px;color:var(--fg);line-height:1.35}
.perf-radio span,.perf-subchk span{display:block;font-size:11.5px;color:var(--muted);line-height:1.5}
.perf-meta{display:inline-block;margin-top:6px;padding:1px 6px;border-radius:5px;background:var(--panel);
 border:1px solid var(--line2);font-size:10.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.perf-savebar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;
 padding:13px 18px;background:var(--panel2);border:1px solid var(--line);border-radius:12px;margin:0 0 18px;box-shadow:var(--shadow)}
.perf-acts{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.perf-acts form{display:inline;margin:0}
.perf-save-note{font-size:12px;color:var(--faint)}
.perf-split{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:14px;margin:0 0 16px}
@media(max-width:820px){.perf-split{grid-template-columns:1fr}}
.perf-card{background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:0 0 16px;box-shadow:var(--shadow-card)}
.perf-split .perf-card{margin:0;display:flex;flex-direction:column;justify-content:space-between}
.perf-card-hd{display:flex;align-items:center;gap:8px;margin:0 0 8px}
.perf-card-hd svg{color:var(--accent-d);flex:none}
.perf-card h2{margin:0;padding:0;border:0;font-size:14.5px;font-weight:600;color:var(--fg)}
.perf-desc{margin:0 0 12px;font-size:12.5px;color:var(--muted);line-height:1.6}
.perf-btn-danger{border-color:var(--neg2);color:var(--neg)}
.perf-btn-danger:hover{background:var(--neg);color:#fff;border-color:var(--neg)}
.perf-tbl-wrap{overflow-x:auto;border:1px solid var(--line2);border-radius:10px}
.perf-tbl{width:100%;border-collapse:collapse;font-size:12.5px;line-height:1.55}
.perf-tbl th,.perf-tbl td{padding:9px 11px;border-bottom:1px solid var(--line2);text-align:left;vertical-align:top}
.perf-tbl th{font-size:11.5px;font-weight:600;color:var(--muted);background:var(--panel);white-space:nowrap}
.perf-tbl tr:last-child td{border-bottom:none}
.perf-tbl .grp td{background:var(--panel);font-size:11.5px;font-weight:600;color:var(--muted);padding:6px 11px;letter-spacing:.02em}
.perf-tag{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;white-space:nowrap}
.perf-tag.on{background:var(--ok-bg);color:var(--ok-fg)}
.perf-tag.off{background:var(--track);color:var(--muted)}
.perf-tag.warn{background:var(--warn-bg);color:var(--warn-fg)}
.perf-cmd{margin:8px 0 0;padding:10px 12px;border-radius:8px;background:var(--panel);border:1px solid var(--line2);
 font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--fg);overflow-x:auto}
.perf-tips{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:12px}
@media(max-width:720px){.perf-tips{grid-template-columns:1fr}}
.perf-tip{padding:9px 12px;border-radius:8px;background:var(--panel);border:1px solid var(--line2);
 font-size:12px;color:var(--muted);line-height:1.55}
.perf-tip b{color:var(--fg)}
"""

_NO_MOTION_CSS = ("\n@view-transition{navigation:none}"
                  "\n.hero,.session-list,.session-row,.donut-arcs{animation:none;transition:none;--tt-sweep:360deg}")
_NO_CV_CSS = "\n.workspace-group,.session-row,.subtree,.row,.row.srow{content-visibility:visible}"
