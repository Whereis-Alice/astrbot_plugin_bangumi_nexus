"""三套卡片版式。外框决定阅读顺序，内容区由共用的语义块填充。"""

from __future__ import annotations

from html import escape


def frame(key: str, hero: str, body: str, footer: str, stamp: str) -> str:
    code = escape(stamp, quote=True)
    if key == "folio":
        top = (
            '<header class="masthead"><span class="press">番<br>映</span>'
            '<span class="nameplate">番剧手帖</span><span class="folio-code">BANGUMI<br>NEXUS</span>'
            f'<span class="running">{code}</span></header>'
        )
        return f'<section class="sheet folio">{top}{hero}<main>{body}</main>{footer}</section>'
    if key == "cinema":
        side = (
            '<aside class="stub"><b>ADMIT ONE</b><span>NEXUS CINEMA</span>'
            f'<i>{code}</i><div class="barcode"></div></aside>'
        )
        return (
            '<section class="sheet cinema"><div class="cinema-head"><div class="screen">'
            '<div class="premiere">◆　 B A N G U M I　 N E X U S　 ◆</div>'
            f"{hero}</div>{side}</div><main>{body}</main>{footer}</section>"
        )
    if key == "transit":
        # 几何站牌和独立的线路栏在每张图里都保持同一方向。
        sign = (
            '<div class="sign"><svg viewBox="0 0 48 48" width="46" height="46" fill="none" '
            'stroke="currentColor" stroke-width="3" stroke-linejoin="round" stroke-linecap="round">'
            '<rect x="9" y="4" width="30" height="32" rx="7"/><path d="M10 23h28M18 36l-6 8M30 36l6 8M16 40h16M18 10h12"/>'
            '<circle cx="16" cy="29" r="1"/><circle cx="32" cy="29" r="1"/></svg>'
            "<span>番剧线</span><small>NEXUS LINE</small></div>"
        )
        board = (
            '<div class="route-board"><b>BN</b><i></i><span>'
            + code
            + "</span><strong>→</strong></div>"
        )
        return (
            f'<section class="sheet transit"><header>{sign}{hero}</header>{board}'
            f'<main><div class="rail"></div>{body}</main>{footer}</section>'
        )
    watermark = f'<div class="stamp">{code}</div>' if stamp else ""
    return f'<div class="sheet">{hero}{body}{footer}{watermark}</div>'


# 长串 URL、长标题、罕见字幕组标签不应撑破列宽。
BASE = """
.para,.brand,.tile-note,.tile-meta,.meta,.cmd,.block-head,.stat,.chip,.tail,.hint,.blurb {overflow-wrap:anywhere}
.tile,.stat,.row .txt,.kv dd,.tile-main,.footer .brand,.hero-main,.day,.col,.cat{min-width:0}
.chip,.row .tail,.block-head .hint{max-width:100%;white-space:normal}
.row .tail{max-width:36%}
.hero-aside{flex-wrap:wrap;max-width:48%}
.hero .stat{flex:1 1 auto;min-width:68px;padding:10px}
.hero-main .chips .chip{font-size:12px}
.stat b{overflow-wrap:anywhere}
.thumb .ph{overflow:hidden}
@media (max-width:740px){
  .canvas{padding:18px}
  .hero{flex-wrap:wrap;gap:12px}
  .hero-aside{max-width:100%}
  .grid.c3,.grid.c4,.week{grid-template-columns:repeat(2,minmax(0,1fr))}
  .grid.c2{grid-template-columns:minmax(0,1fr)}
  .board{grid-template-columns:1fr}
}
"""

FOLIO_CSS = """
.folio{padding:0 38px;background:linear-gradient(90deg,#eee7d6,#fffdf4 5%,#fffdf5 96%,#f9f3e8);
  border:1px solid #bdb6a7;border-radius:2px;box-shadow:0 2px #dfd6c1,0 4px #fffaf0,0 6px #cdc3af,0 14px 26px #362a1e25}
.folio .masthead{display:flex;align-items:center;gap:14px;padding:26px 0 14px;
  border-bottom:4px double var(--text);color:var(--text)}
.folio .press{padding:4px 5px;background:var(--accent);color:#fffaf0;font:700 15px/1.05 var(--font-heading);
  border-radius:4px;outline:1px solid var(--accent);outline-offset:2px;transform:rotate(-3deg)}
.folio .nameplate{font:800 30px var(--font-heading);letter-spacing:.18em}
.folio .folio-code,.folio .running{font:600 11px/1.35 var(--font-mono);letter-spacing:.18em;color:var(--muted)}
.folio .running{margin-left:auto;max-width:35%;overflow-wrap:anywhere}
.folio .hero{display:grid;grid-template-columns:minmax(0,1fr) auto;padding:26px 0;
  align-items:center;gap:14px;background:transparent;border-bottom:1px solid var(--text)}
.folio .mark,.folio .cat-head .ico{display:none}
.folio .title{font-size:35px;font-weight:800;line-height:1.3}
.folio .title.sm{font-size:29px}
.folio .eyebrow{font-size:13px;letter-spacing:.12em;font-weight:700}
.folio .hero-aside{display:flex;gap:0;max-width:300px;align-items:center;justify-content:end}
.folio .stat{border:0;border-left:1px solid var(--border);background:none;border-radius:0;padding:0 13px;min-width:62px}
.folio .stat b{font:600 32px/1 var(--font-heading)}
.folio .stat span{letter-spacing:0;font-size:10px}
.folio .body{padding:24px 0 6px;counter-reset:chapter}
.folio .block{counter-increment:chapter;display:grid;grid-template-columns:120px minmax(0,1fr);gap:10px 20px;
  border-top:1px solid var(--border);padding-top:18px;margin-bottom:22px}
.folio .block> *{grid-column:2}
.folio .block:first-child{padding-top:0;border-top:none}
.folio .block .block-head{grid-column:1;grid-row:1 / span 5;display:block;border-right:1px solid var(--border);padding-right:12px;margin-bottom:0}
.folio .block-head:before{display:block;content:counter(chapter,decimal-leading-zero);font:italic 25px/1 var(--font-heading);
  color:var(--accent);padding-bottom:6px}
.folio .block-head .label{white-space:normal;font-weight:700}
.folio .block-head .hint{display:block;margin-top:6px;line-height:1.55}
.folio .para{font-size:16px;line-height:1.82;color:var(--text)}
.folio .grid.c2,.folio .week{gap:0}
.folio .tile,.folio .day,.folio .cat,.folio .rows,.folio .row{border-radius:0;background:transparent;border:none}
.folio .grid.c2>.tile,.folio .day{border-bottom:1px solid var(--border);padding:16px 12px}
.folio .grid.c2>.tile:nth-child(odd){border-right:1px solid var(--border);padding-left:0}
.folio .grid.c2>.tile:nth-child(even){padding-right:0}
.folio .tile-title,.folio .cat-head b{font-size:18px;font-weight:700}
.folio .block .grid.c2>.tile{display:block}
.folio .block .grid.c2>.tile .thumb:not(.wide){float:left;margin:0 12px 8px 0}
.folio .thumb{border-radius:1px;box-shadow:3px 3px #e6ddc7}
.folio .thumb .ph{background:linear-gradient(135deg,#e9e5d7 50%,#f2ecdd 50%);font-size:34px}
.folio .thumb.lg{height:250px;width:172px}
.folio .row{padding:12px 0;align-items:baseline;border-bottom:1px dotted var(--border-strong)}
.folio .row .idx{font:italic 18px var(--font-heading);color:var(--accent);text-align:left}
.folio .row .txt{font-size:16px}
.folio .cat{border-top:2px solid var(--text);padding:12px 2px}
.folio .board{gap:26px}
.folio .col{gap:12px}
.folio .chip,.folio .notice,.folio .cmd code{border-radius:2px}
.folio .chip{border:none}
.folio .meter,.folio .meter .fill{height:4px;border-radius:0}
.folio .meter .fill{background:var(--accent-alt)}
.folio .footer{margin-top:12px;padding:16px 0 24px;background:none;border-top:4px double var(--text)}
.folio .day.today{box-shadow:inset 0 4px var(--accent);background:#f7f2e6}
@media(max-width:760px){
 .folio{padding:0 24px}.folio .hero,.folio .block{display:block}.folio .hero-aside{margin-top:15px}
 .folio .block-head:before,.folio .block-head .hint{display:inline-block;margin-right:8px}
 .folio .block .block-head{border:none;margin-bottom:12px}
}
"""

CINEMA_CSS = """
.cinema{border:1px solid #9c695e;border-radius:12px;background:#19161f}
.cinema .cinema-head{display:grid;grid-template-columns:minmax(0,1fr) 91px;
  background:radial-gradient(ellipse at 50% -30%,#93434b,#4f2535 52%,#281b27 100%)}
.cinema .screen{padding:25px 28px 0;text-align:center}
.cinema .premiere{font:500 11px var(--font-mono);color:var(--accent);letter-spacing:.23em;
  display:flex;align-items:center;gap:18px}
.cinema .premiere:before,.cinema .premiere:after{content:"";flex:1;border-top:1px solid #d6a97585}
.cinema .hero{display:flex;flex-direction:column;align-items:center;gap:17px;background:none;border:none;padding:22px 0 25px}
.cinema .mark,.cinema .stamp{display:none}
.cinema .hero-main{width:100%}
.cinema .title{font-weight:800;font-size:38px;line-height:1.32;letter-spacing:.055em;
  color:#fff3d6;text-shadow:0 2px 18px #ffa87444}
.cinema .title.sm{font-size:30px}
.cinema .eyebrow{color:#ffba99;letter-spacing:.24em}
.cinema .hero-main .chips{justify-content:center}
.cinema .hero-aside{gap:20px;max-width:100%}
.cinema .stat{display:flex;align-items:baseline;gap:9px;min-width:0;padding:0;background:none;border:none}
.cinema .stat b{font-size:24px;font-weight:600;font-family:var(--font-mono)}
.cinema .stat span{color:#dec6b0}
.cinema .stub{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:space-between;
  gap:12px;padding:22px 14px 18px;border-left:2px dashed #45202a88;
  background:linear-gradient(155deg,#ffdd9b,#f0b276);color:#411d22;overflow:hidden}
.cinema .stub b,.cinema .stub span,.cinema .stub i{font:800 10px/1.3 var(--font-mono);letter-spacing:.08em;text-align:center;overflow-wrap:anywhere;max-width:100%}
.cinema .stub span{font-size:13px}
.cinema .stub i{font-style:normal;border-top:1px solid #7d4832;padding-top:7px}
.cinema .barcode{width:61px;height:43px;background:repeating-linear-gradient(90deg,#4b2224 0 3px,transparent 3px 4px,#4b2224 4px 5px,
  transparent 5px 8px,#4b2224 8px 10px,transparent 10px 13px,#4b2224 13px 14px,transparent 14px 16px)}
.cinema main:before,.cinema main:after{content:"";display:block;height:18px;border-block:5px solid #0d0e14;
  background:repeating-linear-gradient(90deg,#0d0e14 0 12px,#453540 12px 23px,#0d0e14 23px 28px)}
.cinema .body{padding:24px 28px 10px}
.cinema .block-head{justify-content:center;gap:16px}
.cinema .block-head:before,.cinema .block-head .rule{content:"";height:1px;background:#69454a;flex:1}
.cinema .block-head .label{font-size:16px;letter-spacing:.12em;font-weight:700;color:var(--accent)}
.cinema .grid.c2{grid-template-columns:repeat(3,minmax(0,1fr));gap:18px}
.cinema .block .grid.c2{grid-template-columns:repeat(2,minmax(0,1fr))}
.cinema .grid:not(.c1) .tile{display:flex;flex-direction:column;border-radius:4px;padding:0 0 12px;overflow:hidden;
  background:linear-gradient(150deg,#322531,#211d27);border-color:#513a46}
.cinema .grid:not(.c1) .tile-main{padding:0 13px;width:100%}
.cinema .grid:not(.c1) .thumb{width:100%;height:230px;border-radius:0;border:none}
.cinema .block .grid:not(.c1) .thumb{height:183px}
.cinema .thumb{border-radius:4px}
.cinema .thumb .ph{font:700 46px var(--font-heading);background:
  radial-gradient(circle at 65% 76%,#f6c88d 0 8%,transparent 8.3%),
  linear-gradient(145deg,transparent 64%,#311e30 64.3%),linear-gradient(30deg,#532335 28%,transparent 28.3%),
  linear-gradient(#291c2a,#a64c4c)}
.cinema .tile-title{font-size:17px;font-weight:700}
.cinema .chip{border-radius:5px}
.cinema .meter{height:4px}
.cinema .rows{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;border:0;border-radius:0}
.cinema .row{border:1px solid #593846;border-radius:6px;flex-wrap:wrap;align-content:center;background:#291e29}
.cinema .row .idx{color:var(--accent);padding-right:10px;border-right:1px dashed #86594e;font-size:16px}
.cinema .row .tail{margin-left:46px;max-width:80%}
.cinema .row:only-child{grid-column:1 / -1}
.cinema .cat,.cinema .day{border-radius:4px;background:#231b25}
.cinema .cat-head{padding-bottom:10px;margin-bottom:10px;border-bottom:1px solid #785047}
.cinema .cat-head b,.cinema .day-head b{color:#ffdb9c}
.cinema .footer{background:#16131a;border:none;letter-spacing:.04em}
.cinema .footer .brand{font-size:13px;color:var(--accent)}
@media(max-width:740px){
 .cinema .grid.c2{grid-template-columns:repeat(2,minmax(0,1fr))}
 .cinema .rows{display:flex}.cinema .title{font-size:30px}
}
"""

TRANSIT_CSS = """
.transit{background:white;border-radius:14px;box-shadow:0 10px 24px #2036661c}
.transit header{display:grid;grid-template-columns:122px minmax(0,1fr);background:#143978;color:white}
.transit .sign{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;
  font-size:20px;font-weight:700;border-right:1px solid #ffffff50;background:#102952;padding:22px 0}
.transit .sign small{font:600 10px var(--font-mono);letter-spacing:.08em;color:#c1d4fd}
.transit .hero{padding:24px;align-items:center;border:none;flex-wrap:wrap;gap:14px}
.transit .hero .mark{display:none}
.transit .title{font-size:30px;font-weight:750;line-height:1.3;color:#fff}
.transit .hero-main{flex:1 1 260px}
.transit .hero .eyebrow{font-weight:700;color:#ffc376}
.transit .hero .sub,.transit .hero .chip.ghost{color:#e5ebfd}
.transit .hero .chip.ghost{border-color:#ffffff40}
.transit .stat{border:1px solid #ffffff42;border-radius:4px;background:#102952;padding:10px 9px}
.transit .stat span{font-size:10px;color:#c1d4fd;letter-spacing:0}
.transit .stat b{font:700 24px var(--font-mono);color:#fff}
.transit .stat b.accent{color:#ffb05e}
.transit .route-board{height:36px;padding:0 28px;display:flex;gap:13px;align-items:center;
  color:var(--text);background:#ffb552;font:800 13px var(--font-mono);letter-spacing:.15em}
.transit .route-board b{font-size:16px}
.transit .route-board strong{font-size:24px}
.transit .route-board i{height:2px;flex:1;background:#22395d}
.transit main{position:relative;padding-left:48px}
.transit .rail{position:absolute;top:32px;bottom:34px;left:34px;width:4px;border-radius:4px;background:#194ea8}
.transit .rail:before,.transit .rail:after{position:absolute;left:-6px;content:"";height:16px;width:16px;border-radius:50%;
  border:4px solid #194ea8;background:white;box-sizing:border-box}
.transit .rail:before{top:0}.transit .rail:after{bottom:0}
.transit .body{padding:18px 26px 12px 16px}
.transit .grid.c2,.transit .week{grid-template-columns:minmax(0,1fr);gap:0}
.transit .grid.c2>.tile,.transit .day,.transit .block{position:relative}
.transit .body>.grid.c2>.tile:before,.transit .body>.block:before,.transit .day:before{
  content:"";position:absolute;left:-36px;top:17px;width:16px;height:16px;box-sizing:border-box;
  background:white;border:4px solid #194ea8;border-radius:50%;box-shadow:0 0 0 4px white}
.transit .body>.block:before{top:7px;border-color:#ec7029}
.transit .body>.grid>.tile:first-child:before,.transit .day.today:before{border-color:#ec7029}
.transit .grid.c2>.tile,.transit .day{padding:14px 0;border:none;border-bottom:1px solid #bfcde1;background:none;border-radius:0}
.transit .grid.c2>.tile:last-child,.transit .day:last-child{border-bottom:none}
.transit .tile,.transit .thumb,.transit .chip,.transit .cat,.transit .notice,.transit .rows{border-radius:5px}
.transit .thumb:not(.lg):not(.wide){width:66px;height:88px}
.transit .thumb .ph{background:linear-gradient(140deg,#f6faff 66%,#dee9ff 66%);font-weight:700}
.transit .tile-title{font-size:18px;font-weight:750}
.transit .body>.grid.c2 .tile-main{display:grid;grid-template-columns:minmax(0,1fr) 150px;align-items:center;column-gap:24px}
.transit .body>.grid.c2 .tile-main>*{grid-column:1}
.transit .body>.grid.c2 .tile-main .meter-tag{grid-column:2;grid-row:1;align-items:center;font-size:13px}
.transit .body>.grid.c2 .tile-main .meter-tag b{font-size:19px;color:var(--accent)}
.transit .body>.grid.c2 .tile-main .meter{grid-column:2;grid-row:2;margin-top:0}
.transit .meter,.transit .meter .fill{border-radius:0}
.transit .meter .fill{background:repeating-linear-gradient(90deg,#16499f 0 12px,transparent 12px 15px)}
.transit .block-head{background:#eaf0fa;border-radius:4px;padding:5px 10px}
.transit .block-head .label{font-weight:700;font-size:16px;color:#103d85}
.transit .rows{border:none;gap:0}
.transit .row{padding:11px 12px;background:#f3f7fc}
.transit .row:nth-child(even){background:white}
.transit .row .idx{font-size:15px;line-height:24px;border-radius:4px;background:#143978;color:white;text-align:center}
.transit .row .txt{font-size:16px;font-weight:600}
.transit .row .txt small{font-weight:400}
.transit .day{display:grid;grid-template-columns:120px 1fr;gap:18px}
.transit .day.today{box-shadow:none}
.transit .day-head{flex-direction:column;gap:4px;border:0}
.transit .day ul{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.transit .cat{padding:0 14px 8px;background:white}
.transit .cat-head{border-radius:5px 5px 0 0;margin:0 -14px 9px;padding:10px 14px;background:#143978;color:white}
.transit .cat-head b,.transit .cat-head i{color:white}
.transit .footer{padding:15px 28px;background:#102952}
.transit .footer .brand,.transit .footer .meta{color:#edf4ff}
@media(max-width:730px){
 .transit header{grid-template-columns:95px minmax(0,1fr)}
 .transit .body>.grid.c2 .tile-main{display:block}
 .transit .hero-aside{max-width:100%}
}
"""

STYLES = {"folio": FOLIO_CSS, "cinema": CINEMA_CSS, "transit": TRANSIT_CSS}
