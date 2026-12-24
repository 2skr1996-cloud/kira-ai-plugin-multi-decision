  function pricingCalSpanText(){
    var s = pricingCal.start, e = pricingCal.end;
    if(s && e) return pdSpanText(s, e);
    return s ? (pdShort(s) + " 起") : "点日期选区间";
  }
  // 用户 m29947：点开面板时把当前区间灌进日历，左边那个月是「相关月份的前一个月」。
  function seedPricingCal(target, start, end){
    pricingCal.target = target || "trend";
    pricingCal.start = start || "";
    pricingCal.end = end || "";
    var base = pdParse(start || "") || pdToday();
    var prev = new Date(base.getFullYear(), base.getMonth() - 1, 1);
    pricingCal.ym = prev.getFullYear() + "-" + ("0" + (prev.getMonth() + 1)).slice(-2);
  }
  // 用户 m29947：右上角只留一个按钮（显示当前区间），点开才是快捷区间 + 两个日历。
  function pricingTrendRangeLabel(){
    if(pricingTrendMode === "custom" && pricingCustom.start && pricingCustom.end)
      return pdSpanText(pricingCustom.start, pricingCustom.end);
    if(pricingTrendMode === "thisweek") return "本周";
    if(pricingTrendMode === "lastweek") return "上周";
    if(pricingTrendMode === "month") return "本月";
    if(pricingTrendMode === "lastmonth") return "上月";
    return "默认";
  }
  function pricingTrendRangeHtml(){
    return "<button type='button' class='prb pdp-btn" + (pricingCal.open ? " on" : "") +
           "' data-trange='1'>" + esc(pricingTrendRangeLabel()) + " ▾</button>";
  }
  function pricingTrendPopHtml(){
    var opts = [{ k: "default", t: "默认" }, { k: "thisweek", t: "本周" }, { k: "lastweek", t: "上周" },
                { k: "month", t: "本月" }, { k: "lastmonth", t: "上月" }];
    return "<div class='pdp pdp-trend'>" +
      "<div class='pdp-q'>" + opts.map(function(o){
        return "<button type='button' class='pdp-qb" + (pricingTrendMode === o.k ? " on" : "") +
               "' data-prange='" + o.k + "'>" + o.t + "</button>";
      }).join("") + "</div>" +
      pricingCalPairHtml() +
      // 用户 m20864 图2：日历下面补一行小图例，说明格子的三种底色。
      "<div class='pcal-mk'><span><i class='we'></i>周末</span><span><i class='ho'></i>节假日</span>" +
      "<span><i class='wo'></i>调休上班</span></div>" +
      "<div class='pdp-f'><span class='pdp-span'>" + esc(pricingCalSpanText()) + "</span>" +
      "<button type='button' class='pdp-ok' data-cal-apply='1'>应用</button></div>" +
      "</div>";
  }

  // 环形扇区：外圈 r、内圈 ir，从 a1 扫到 a2（弧度，0 在 3 点方向）。
  function pieArc(cx, cy, r, ir, a1, a2){
    var large = (a2 - a1) > Math.PI ? 1 : 0;
    var pt = function(rad, ang){
      return (cx + rad * Math.cos(ang)).toFixed(2) + " " + (cy + rad * Math.sin(ang)).toFixed(2);
    };
    return "M" + pt(r, a1) + "A" + r + " " + r + " 0 " + large + " 1 " + pt(r, a2) +
           "L" + pt(ir, a2) + "A" + ir + " " + ir + " 0 " + large + " 0 " + pt(ir, a1) + "Z";
  }

  // 用户 m21274：柱子改成按功能——决策 / JEV 决策 / 回复各自的 token 用量，柱顶写数字；
  // 折线还是当天的总花费，右边单独一根价格轴；价格标签永远在点上方。
  // 用户第 ⑦ 条：Alife 用了嵌入 / 排序 / LLM 三个模型（LLM 当记忆用），这三类也要各占一根柱子。
  // 数据源由后端 /pricing/trend 每个 point 的 kinds 给，结构跟 decision / jev / reply 一样：
  // { input, cached, output, tokens, rounds, cost, priced, estimated }。
  // 用户 m12780 第 ⑦ 条：这三类不是写死的——后端响应顶层带 extra_kinds（探针按真实调用过的
  // 插件和模型种类生成），这里先放一份默认值，收到响应后由 fnSyncExtra 就地替换。
  // 形如 { key: "alife_memory_z_llm", label: "Alife 记忆", short: "记忆", color: "#ec4899" }。
  var FN_EXTRA = [
    { key: "alife_memory_z_llm", label: "Alife 记忆", short: "记忆", color: "#ec4899" },
    { key: "alife_memory_z_embed", label: "Alife 嵌入", short: "嵌入", color: "#f59e0b" },
    { key: "alife_memory_z_rerank", label: "Alife 排序", short: "排序", color: "#14b8a6" }
  ];
  var FN_BASE_KEYS = ["decision", "jev", "reply"];
  var FN_KEYS = FN_BASE_KEYS.concat(FN_EXTRA.map(function(x){ return x.key; }));
  var FN_COLORS = { decision: "#3b82f6", jev: "#8b5cf6", reply: "#10b981" };
  // 柱子按 命中输入（最深）→ 未命中输入（次深）→ 输出（最浅）从下往上拼三段，色相不变。
  var FN_SEG = {
    decision: { cached: "#1d4ed8", input: "#3b82f6", output: "#93c5fd" },
    jev: { cached: "#6d28d9", input: "#8b5cf6", output: "#c4b5fd" },
    reply: { cached: "#047857", input: "#10b981", output: "#6ee7b7" }
  };
  var BAR_MINIMAL_SEG = { cached: "#334155", input: "#64748b", output: "#cbd5e1" };
  function _hexToRgb(hex){
    var m = /^#([0-9a-f]{6})$/i.exec(String(hex || "").trim());
    if(!m) return null;
    var n = parseInt(m[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }
  function _rgbToHex(r, g, b){
    var cl = function(v){ v = Math.max(0, Math.min(255, Math.round(v))); return ("0" + v.toString(16)).slice(-2); };
    return "#" + cl(r) + cl(g) + cl(b);
  }
  function fnSegFromColor(hex){
    var rgb = _hexToRgb(hex);
    if(!rgb) return { cached: hex, input: hex, output: hex };
    return {
      cached: _rgbToHex(rgb[0] * 0.72, rgb[1] * 0.72, rgb[2] * 0.72),
      input: hex,
      output: _rgbToHex(rgb[0] + (255 - rgb[0]) * 0.46, rgb[1] + (255 - rgb[1]) * 0.46, rgb[2] + (255 - rgb[2]) * 0.46)
    };
  }
  function barTopPath(x, y, w, h, r){
    var rr = Math.max(0, Math.min(r, w / 2, h));
    var x0 = x, x1 = x + w, y0 = y, y1 = y + h;
    return "M" + x0.toFixed(1) + " " + y1.toFixed(1) +
           "L" + x0.toFixed(1) + " " + (y0 + rr).toFixed(1) +
           "Q" + x0.toFixed(1) + " " + y0.toFixed(1) + " " + (x0 + rr).toFixed(1) + " " + y0.toFixed(1) +
           "L" + (x1 - rr).toFixed(1) + " " + y0.toFixed(1) +
           "Q" + x1.toFixed(1) + " " + y0.toFixed(1) + " " + x1.toFixed(1) + " " + (y0 + rr).toFixed(1) +
           "L" + x1.toFixed(1) + " " + y1.toFixed(1) + "Z";
  }
  var FN_LABELS = { decision: "决策", jev: "JEV 决策", reply: "回复" };
  // 用户本轮第 ④ 条：额外类的名字要「先读插件名自动命名，联动的插件再单独调整」——
  // 自动命名由后端 extra_kinds 的 plugin_name / label 给，这里单独记一份「这一类属于哪个插件」，
  // 饼图左图例的 title 和设置页的命名块都按它拼全名。
  var FN_PLUGIN = {};
  // 全名 = 插件名 + 功能名。后端给的 label 一般已经带了插件名（"Alife 长期记忆·Z 排序"），
  // 带了就不再重复拼；只给了功能名（或还是本地默认值）时用 FN_PLUGIN 补上插件名。
  function fnFullName(k, extra){
    var lab = String(extra ? extra.label : (FN_LABELS[k] || FN_SHORT[k] || k));
    var pn = String((extra ? extra.plugin_name : FN_PLUGIN[k]) || "");
    if(pn && lab.indexOf(pn) !== 0){ return pn + " " + lab; }
    return lab;
  }
  // 新加进来的类按主色自动派生「深（命中）→ 中（未命中）→ 浅（输出）」三段；FN_EXTRA 里带了 seg 就直接用。
  FN_EXTRA.forEach(function(x){
    FN_COLORS[x.key] = x.color;
    FN_LABELS[x.key] = x.label;
    FN_PLUGIN[x.key] = String(x.plugin_name || "");
    FN_SEG[x.key] = x.seg || fnSegFromColor(x.color);
  });
  // 极简模式：所有柱子合成一根，灰蓝系同样按 深→中→浅 堆叠三段。
  var BAR_SIMPLE_COLOR = "#64748b";
  var BAR_MODE_KEY = "mdp_bar_mode";
  var BAR_SIMPLE_KEY = "mdp_bar_simple";
  var BAR_HIDDEN_KEY = "mdp_bar_hidden";
  var FN_SUBAGENT = {};
  var BAR_SIMPLE_GROUPS = [
    { key: "__g_decision", label: "决策", color: "#3b82f6",
      seg: { cached: "#1d4ed8", input: "#3b82f6", output: "#93c5fd" }, group: "decision" },
    { key: "__g_reply", label: "回复", color: "#10b981",
      seg: { cached: "#047857", input: "#10b981", output: "#6ee7b7" }, group: "reply" },
    { key: "__g_plugin", label: "插件", color: "#ec4899",
      seg: { cached: "#be185d", input: "#ec4899", output: "#f9a8d4" }, group: "plugin" }
  ];
  // 用户 m20864 图4：这段天数太多、分项柱挤不下了就自动降档——标记只用于卡头那枚「已自动简化」。
  var pricingBarAutoSimple = false;
  var pricingBarEffMode = "simple";
  // 用户 m20864 图5：上一帧每个数据点的纵坐标，重画后按日期配对，用高度差决定曲线要不要做升降过渡。
  var pricingLineYPrev = null;

  // 图 1：三档互斥切换（极简模式 minimal / 简化模式 simple / 分项模式 detail），默认简化模式。
  function barMode(){
    try{
      var m = localStorage.getItem(BAR_MODE_KEY);
      if(m === "minimal" || m === "simple" || m === "detail") return m;
    }catch(e){}
    return "simple";
  }
  function barSetMode(m){
    if(m !== "minimal" && m !== "simple" && m !== "detail") m = "simple";
    try{ localStorage.setItem(BAR_MODE_KEY, m); }catch(e){}
  }
  function barSimpleOn(){
    return barMode() === "minimal";
  }
  function barSetSimple(on){
    barSetMode(on ? "minimal" : "detail");
  }
  function barToggleSimple(){
    barSetMode(barMode() === "minimal" ? "detail" : "minimal");
    paintPricingTrend();
  }
  // 用户第 ⑦ 条：图例点一下隐藏那一类柱子，状态存被隐藏的 key 数组。
  function barHiddenKeys(){
    try{
      var raw = localStorage.getItem(BAR_HIDDEN_KEY);
      var arr = raw ? JSON.parse(raw) : [];
      return Object.prototype.toString.call(arr) === "[object Array]" ? arr : [];
    }catch(e){ return []; }
  }
  function barSetHiddenKeys(arr){
    try{ localStorage.setItem(BAR_HIDDEN_KEY, JSON.stringify(arr)); }catch(e){}
  }
  function barToggleHidden(k){
    if(!k){ return; }
    var cur = barHiddenKeys(), i = cur.indexOf(k);
    if(i >= 0){ cur.splice(i, 1); }else{ cur.push(k); }
    barSetHiddenKeys(cur);
    paintPricingTrend();
  }
  function barSeriesForMode(mode){
    if(mode === "minimal"){
      return [{ key: "__all", label: "合计", color: BAR_SIMPLE_COLOR, seg: BAR_MINIMAL_SEG, group: "all", all: true }];
    }
    if(mode === "simple"){
      return BAR_SIMPLE_GROUPS.slice();
    }
    var hid = barHiddenKeys();
    return FN_KEYS.filter(function(k){ return hid.indexOf(k) < 0; }).map(function(k){
      return { key: k, label: FN_LABELS[k], color: FN_COLORS[k], seg: FN_SEG[k] || fnSegFromColor(FN_COLORS[k]), all: false };
    });
  }
  // 一根柱子 = 一个 series：极简一根合计、简化三根（决策 / 回复含子代理 / 插件）、分项每类一根。
  function barSeries(){
    return barSeriesForMode(barMode());
  }
  function barGroupKeys(group){
    if(group === "decision") return ["decision", "jev"];
    if(group === "reply"){
      var out = ["reply"];
      FN_EXTRA.forEach(function(x){ if(x && FN_SUBAGENT[x.key]) out.push(x.key); });
      return out;
    }
    if(group === "plugin"){
      var pl = [];
      FN_EXTRA.forEach(function(x){ if(x && !FN_SUBAGENT[x.key]) pl.push(x.key); });
      return pl;
    }
    return [];
  }
  // 用户 m22998：柱高按 输入 + 命中 + 输出 三段之和算。
  function barParts(p, s){
    var inp = 0, cac = 0, out = 0, cost = 0, priced = true, est = false;
    var add = function(b){
      b = b || {};
      inp += Number(b.input) || 0;
      cac += Number(b.cached) || 0;
      out += Number(b.output) || 0;
      cost += Number(b.cost) || 0;
      if(b.priced === false){ priced = false; }
      if(b.estimated){ est = true; }
    };
    if(s.all){
      FN_KEYS.forEach(function(k){ add((p.kinds || {})[k]); });
    }else if(s.group){
      barGroupKeys(s.group).forEach(function(k){ add((p.kinds || {})[k]); });
    }else{
      add((p.kinds || {})[s.key]);
    }
    return { input: inp, cached: cac, output: out, cost: cost, tok: inp + out,
             priced: priced, estimated: est };
  }
  // 非分项模式下点击某根柱子，展开对应分组（决策 / 回复 / 插件 / 全部）的明细弹层。
  var pricingDayModalState = { dayIdx: -1, dayKey: "", group: "all" };
  function _findPricingPoint(pts, dayIdx, dayKey){
    pts = pts || [];
    if(dayKey){
      for(var i = 0; i < pts.length; i++){
        var pt = pts[i];
        if(pt && (String(pt.key || "") === dayKey || String(pt.label || "") === dayKey)){
          return { p: pt, idx: i };
        }
      }
    }
    if(isFinite(dayIdx) && dayIdx >= 0 && dayIdx < pts.length){
      return { p: pts[dayIdx], idx: dayIdx };
    }
    return null;
  }
  function pricingDayGroupMeta(group){
    if(group === "decision"){
      return { group: "decision", label: "决策", title: "决策明细", color: "#3b82f6",
               seg: FN_SEG.decision, keys: barGroupKeys("decision") };
    }
    if(group === "reply"){
      return { group: "reply", label: "回复", title: "回复明细", color: "#10b981",
               seg: FN_SEG.reply, keys: barGroupKeys("reply") };
    }
    if(group === "plugin"){
      return { group: "plugin", label: "插件", title: "插件明细", color: "#ec4899",
               seg: BAR_SIMPLE_GROUPS[2].seg, keys: barGroupKeys("plugin") };
    }
    return { group: "all", label: "全部", title: "当日明细", color: "#64748b",
             seg: BAR_MINIMAL_SEG, keys: FN_KEYS.slice() };
  }
  function closePricingDayModal(){
    var m = document.getElementById("pday-modal");
    if(m) m.hidden = true;
  }
  function pricingDayModalHtml(p, group){
    var g = (group === "decision" || group === "reply" || group === "plugin") ? group : "all";
    var meta = pricingDayGroupMeta(g);
    var kindsMap = (p && p.kinds) || {};
    var sumKeys = function(keys){
      var tok = 0, cost = 0;
      keys.forEach(function(k){
        var b = kindsMap[k] || {};
        tok += (Number(b.input) || 0) + (Number(b.output) || 0);
        cost += Number(b.cost) || 0;
      });
      return { tok: tok, cost: cost };
    };
    var dayAll = sumKeys(FN_KEYS);
    var availGroups = ["decision", "reply", "plugin"].filter(function(gk){
      var s = sumKeys(barGroupKeys(gk));
      return s.tok > 0 || s.cost > 0;
    });
    var rows = [], tokSum = 0, hitSum = 0, inpSum = 0, uncSum = 0, outSum = 0, costSum = 0, roundsSum = 0;
    meta.keys.forEach(function(k){
      var b = kindsMap[k] || {};
      var inp = Number(b.input) || 0, cac = Number(b.cached) || 0, out = Number(b.output) || 0;
      var unc = Math.max(0, inp - cac);
      var tok = inp + out, cost = Number(b.cost) || 0;
      var rds = Number(b.rounds) || 0;
      if(tok <= 0 && cost <= 0) return;
      tokSum += tok; hitSum += cac; inpSum += inp; uncSum += unc; outSum += out; costSum += cost; roundsSum += rds;
      rows.push({
        key: k, label: fnFullName(k), color: FN_COLORS[k] || "#64748b",
        subagent: !!FN_SUBAGENT[k],
        inp: inp, unc: unc, cac: cac, out: out, tok: tok, cost: cost, rounds: rds,
        hit: inp > 0 ? Math.min(100, cac * 100 / inp) : 0
      });
    });
    rows.sort(function(a, b){ return b.tok - a.tok || b.cost - a.cost; });
    var cur = (pricingTrend && pricingTrend.currency) ? String(pricingTrend.currency) : "";
    var title = esc(String((p && (p.label || p.key)) || "当日"));
    var hitAll = inpSum > 0 ? Math.min(100, hitSum * 100 / inpSum).toFixed(1) + "%" : "—";
    var tabList = [{ g: "all", label: "全部" }];
    availGroups.forEach(function(gk){
      tabList.push({ g: gk, label: pricingDayGroupMeta(gk).label });
    });
    var tabsHtml = availGroups.length > 1
      ? "<div class='pdm-tabs' role='tablist' aria-label='分组切换'>" + tabList.map(function(tb){
          var active = tb.g === g;
          return "<button type='button' class='pdm-tab" + (active ? " on" : "") + "' role='tab' aria-selected='" +
            (active ? "true" : "false") + "' data-pdm-group='" + tb.g + "'>" + esc(tb.label) + "</button>";
        }).join("") + "</div>"
      : "";
    var head = "<div class='pdm-head'>" +
      "<span class='pdm-hdot' style='background:" + esc(meta.color) + "'></span>" +
      "<div class='pdm-hinfo'>" +
        "<div class='pdm-title'>" + title + " · " + esc(meta.title) + "</div>" +
        "<div class='pdm-sub'>共 " + rows.length + " 项 · 命中率 " + hitAll + "</div>" +
      "</div>" +
      tabsHtml +
      "<button type='button' class='pdm-x' data-pday-close='1' aria-label='关闭'>×</button>" +
    "</div>";
    var cardOpen = "<div class='pdm-card' style='--pdm-acc:" + esc(meta.color) + "' role='dialog' aria-modal='true' tabindex='-1'>";
    if(!rows.length){
      return cardOpen + head + "<div class='pdm-empty'>这一天「" + esc(meta.label) + "」没有可拆分的用量明细。</div></div>";
    }
    var tokShareTxt = (g !== "all" && dayAll.tok > 0)
      ? ("占当日 " + (tokSum * 100 / dayAll.tok).toFixed(1) + "%")
      : "当日合计";
    var costShareTxt = (g !== "all" && dayAll.cost > 0)
      ? ("占当日 " + (costSum * 100 / dayAll.cost).toFixed(1) + "%")
      : (costSum > 0 ? "当日总价" : "未产生费用");
    var kpis = "<div class='pdm-kpis'>" +
      "<div class='pdm-kpi'><span class='pdm-kl'>总用量</span><b class='pdm-kv'>" + esc(fmtBig(tokSum)) + "</b><span class='pdm-ks'>" + esc(tokShareTxt) + "</span></div>" +
      "<div class='pdm-kpi'><span class='pdm-kl'>命中率</span><b class='pdm-kv'>" + esc(hitAll) + "</b><span class='pdm-ks'>命中 " + esc(fmtBig(hitSum)) + "</span></div>" +
      "<div class='pdm-kpi'><span class='pdm-kl'>花费</span><b class='pdm-kv'>" + esc(priceMoneyText(costSum) + (cur ? " " + cur : "")) + "</b><span class='pdm-ks'>" + esc(costShareTxt) + "</span></div>" +
      "<div class='pdm-kpi'><span class='pdm-kl'>" + (roundsSum > 0 ? "调用轮次" : "明细项") + "</span><b class='pdm-kv'>" +
        esc(roundsSum > 0 ? (roundsSum + " 轮") : (rows.length + " 项")) + "</b><span class='pdm-ks'>" +
        esc(roundsSum > 0 ? (rows.length + " 个分项") : "用量分项") + "</span></div>" +
    "</div>";
    var ang = -Math.PI / 2, arcs = "";
    rows.forEach(function(r){
      var frac = tokSum > 0 ? r.tok / tokSum : 0;
      if(frac <= 0) return;
      if(frac >= 0.9999){
        arcs += "<circle cx='58' cy='58' r='43' fill='none' stroke='" + esc(r.color) + "' stroke-width='18'></circle>";
      }else{
        arcs += "<path d='" + pieArc(58, 58, 52, 34, ang, ang + frac * Math.PI * 2) + "' fill='" + esc(r.color) + "'></path>";
      }
      ang += frac * Math.PI * 2;
    });
    var ring = "<figure class='pdm-ring'><svg viewBox='0 0 116 116' aria-hidden='true'>" + arcs + "</svg>" +
      "<div class='pdm-ring-center'><b>" + esc(fmtBig(tokSum)) + "</b><span>token</span></div></figure>";
    var compDen = (hitSum + uncSum + outSum) || 1;
    var pCac = hitSum * 100 / compDen, pUnc = uncSum * 100 / compDen, pOut = outSum * 100 / compDen;
    var segBar = "<div class='pdm-segbar'>" +
      (hitSum > 0 ? "<i style='flex:" + hitSum + " 1 0;background:" + esc(meta.seg.cached) + "' title='命中输入 " + esc(fmtBig(hitSum)) + "'></i>" : "") +
      (uncSum > 0 ? "<i style='flex:" + uncSum + " 1 0;background:" + esc(meta.seg.input) + "' title='未命中 " + esc(fmtBig(uncSum)) + "'></i>" : "") +
      (outSum > 0 ? "<i style='flex:" + outSum + " 1 0;background:" + esc(meta.seg.output) + "' title='输出 " + esc(fmtBig(outSum)) + "'></i>" : "") +
    "</div>";
    var segLeg = "<div class='pdm-segleg'>" +
      "<div class='pdm-segitem'><span class='pdm-segl'><i class='pdm-segd' style='background:" + esc(meta.seg.cached) + "'></i>命中输入</span><b class='pdm-segv'>" + esc(fmtBig(hitSum)) + " · " + pCac.toFixed(1) + "%</b></div>" +
      "<div class='pdm-segitem'><span class='pdm-segl'><i class='pdm-segd' style='background:" + esc(meta.seg.input) + "'></i>未命中</span><b class='pdm-segv'>" + esc(fmtBig(uncSum)) + " · " + pUnc.toFixed(1) + "%</b></div>" +
      "<div class='pdm-segitem'><span class='pdm-segl'><i class='pdm-segd' style='background:" + esc(meta.seg.output) + "'></i>输出</span><b class='pdm-segv'>" + esc(fmtBig(outSum)) + " · " + pOut.toFixed(1) + "%</b></div>" +
    "</div>";
    var comp = "<div class='pdm-comp'>" + ring + "<div class='pdm-comp-r'>" +
      "<div class='pdm-comp-hd'><span>Token 构成</span><span class='pdm-comp-note'>对应柱段（深→浅）</span></div>" +
      segBar + segLeg + "</div></div>";
    var trs = rows.map(function(r){
      var pctN = tokSum > 0 ? (r.tok * 100 / tokSum) : 0;
      var pct = tokSum > 0 ? pctN.toFixed(1) + "%" : "—";
      var tag = r.subagent ? "<span class='pdm-tag'>子代理</span>" : "";
      return "<tr><td><span class='pdm-name'><span class='pdm-dot' style='background:" + esc(r.color) + "'></span>" +
        esc(r.label) + tag + "</span></td>" +
        "<td class='num'>" + esc(fmtBig(r.cac)) + "</td>" +
        "<td class='num'>" + esc(fmtBig(r.unc)) + "</td>" +
        "<td class='num'>" + esc(fmtBig(r.out)) + "</td>" +
        "<td class='num'>" + esc(r.hit.toFixed(1) + "%") + "</td>" +
        "<td class='num'>" + esc(priceMoneyText(r.cost)) + "</td>" +
        "<td class='num'><div class='pdm-share'><span>" + esc(pct) + "</span>" +
          "<span class='pdm-share-bar'><i style='width:" + Math.max(0, Math.min(100, pctN)).toFixed(1) + "%;background:" + esc(r.color) + "'></i></span></div></td></tr>";
    }).join("");
    var table = "<div class='pdm-table-wrap'><table class='pdm-table'><thead><tr>" +
      "<th>分项</th><th class='num'>命中输入</th><th class='num'>未命中</th><th class='num'>输出</th>" +
      "<th class='num'>命中率</th><th class='num'>花费" + (cur ? "(" + esc(cur) + ")" : "") + "</th><th class='num'>占比</th>" +
      "</tr></thead><tbody>" + trs + "</tbody></table></div>";
    return cardOpen + head + kpis + comp + table + "</div>";
  }
  function openPricingDayModal(dayIdx, group, dayKey){
    var pts = (pricingTrend && pricingTrend.points) || [];
    var hit = _findPricingPoint(pts, dayIdx, dayKey);
    if(!hit || !hit.p) return;
    var p = hit.p;
    var resolvedKey = String(p.key || p.label || "");
    var g = (group === "decision" || group === "reply" || group === "plugin") ? group : "all";
    pricingDayModalState = { dayIdx: hit.idx, dayKey: resolvedKey, group: g };
    var host = document.getElementById("pday-modal");
    if(!host){
      host = document.createElement("div");
      host.id = "pday-modal";
      host.addEventListener("click", function(ev){
        var t = ev.target;
        if(!t) return;
        var tab = t.closest && t.closest("[data-pdm-group]");
        if(tab){
          var ng = tab.getAttribute("data-pdm-group") || "all";
          var curPts = (pricingTrend && pricingTrend.points) || [];
          var found = _findPricingPoint(curPts, pricingDayModalState.dayIdx, pricingDayModalState.dayKey);
          if(found && found.p){
            pricingDayModalState.dayIdx = found.idx;
            pricingDayModalState.group = ng;
            host.innerHTML = pricingDayModalHtml(found.p, ng);
          }
          return;
        }
        if(t === host || (t.closest && t.closest("[data-pday-close]"))){
          closePricingDayModal();
        }
      });
      document.body.appendChild(host);
    }
    host.innerHTML = pricingDayModalHtml(p, g);
    host.hidden = false;
  }
  document.addEventListener("keydown", function(ev){
    if(ev.key === "Escape"){ closePricingDayModal(); }
  });
  // 用户第 ⑦ 条：三档模式切换、图例点击与柱子点击均走 document 捕获委托。
  document.addEventListener("click", function(ev){
    var t = ev.target;
    if(!t || !t.closest){ return; }
    var mb = t.closest("[data-barmode]");
    if(mb){
      var nextMode = mb.getAttribute("data-barmode");
      if(nextMode && nextMode !== barMode()){
        barSetMode(nextMode);
        paintPricingTrend();
      }
      return;
    }
    var sb = t.closest("[data-barsimple]");
    if(sb){ barToggleSimple(); return; }
    var dc = t.closest("[data-dayidx]");
    if(dc){
      var idx = Number(dc.getAttribute("data-dayidx"));
      var grp = dc.getAttribute("data-bargroup") || "all";
      var dkey = dc.getAttribute("data-daykey") || "";
      if((isFinite(idx) && idx >= 0) || dkey){ openPricingDayModal(idx, grp, dkey); }
      return;
    }
    var lg = t.closest(".pbl[data-fnkey]");
    if(lg){ barToggleHidden(lg.getAttribute("data-fnkey")); }
  }, true);

  // 用户 m29478：折线换成曲线——Catmull-Rom 转三次贝塞尔，控制点夹在绘图区里，不会甩出上下边界。
  function smoothLinePath(pts, top, bottom){
    if(!pts || pts.length < 2) return "";
    var d = "M" + pts[0][0].toFixed(1) + " " + pts[0][1].toFixed(1);
    for(var i = 0; i < pts.length - 1; i++){
      var p0 = pts[i - 1] || pts[i], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2;
      var t = 0.16;
      var c1x = p1[0] + (p2[0] - p0[0]) * t, c1y = p1[1] + (p2[1] - p0[1]) * t;
      var c2x = p2[0] - (p3[0] - p1[0]) * t, c2y = p2[1] - (p3[1] - p1[1]) * t;
      if(c1y < top) c1y = top;
      if(c1y > bottom) c1y = bottom;
      if(c2y < top) c2y = top;
      if(c2y > bottom) c2y = bottom;
      d += "C" + c1x.toFixed(1) + " " + c1y.toFixed(1) + " " + c2x.toFixed(1) + " " + c2y.toFixed(1) +
           " " + p2[0].toFixed(1) + " " + p2[1].toFixed(1);
    }
    return d;
  }

  // 用户 m29947：记分牌式翻字——只让变了的那个字上下滚，没变的原地不动。
  var _rollPrev = {}, _measCtx = null, _svgFontFam = "";
  function _rollFontFam(){
    if(_svgFontFam) return _svgFontFam;
    try{
      var el = document.querySelector("#p-charts .pchart-svg");
      if(el){
        var f = getComputedStyle(el).fontFamily || "";
        if(f) _svgFontFam = f;
      }
    }catch(e){}
    return _svgFontFam || "sans-serif";
  }
  function _rollMeasure(txt){
    if(!_measCtx){ _measCtx = document.createElement("canvas").getContext("2d"); }
    _measCtx.font = "12px " + _rollFontFam();
    return _measCtx.measureText(txt).width;
  }
  function _rollChars(txt, prev){
    var out = [];
    for(var i = 0; i < txt.length; i++){
      var ch = txt.charAt(i);
      var same = i < prev.length && prev.charAt(i) === ch;
      var up = i < prev.length ? (ch > prev.charAt(i)) : true;
      out.push({ ch: ch, same: same, up: up });
    }
    return out;
  }
  function svgRollText(key, txt, x, y, anchor, cls){
    var prev = _rollPrev[key];
    _rollPrev[key] = txt;
    if(prev === undefined || prev === txt || !pricingAnimDir){
      return "<text class='" + cls + "' x='" + x + "' y='" + y + "' text-anchor='" + anchor + "'>" + esc(txt) + "</text>";
    }
    var total = _rollMeasure(txt);
    var cx = anchor === "end" ? x - total : (anchor === "middle" ? x - total / 2 : x);
    var out = "";
    _rollChars(txt, prev).forEach(function(c){
      var w = _rollMeasure(c.ch);
      if(c.ch !== " "){
        out += "<text class='" + cls + (c.same ? "" : (" droll" + (c.up ? "" : " dn"))) +
               "' x='" + cx.toFixed(2) + "' y='" + y + "' text-anchor='start'>" + esc(c.ch) + "</text>";
      }
      cx += w;
    });
    return out;
  }
  function htmlRollText(key, txt){
    var prev = _rollPrev[key];
    _rollPrev[key] = txt;
    if(prev === undefined || prev === txt || !pricingAnimDir) return esc(txt);
    return _rollChars(txt, prev).map(function(c){
      if(c.ch === " ") return " ";
      return "<span class='droll" + (c.same ? " still" : (c.up ? "" : " dn")) + "'>" + esc(c.ch) + "</span>";
    }).join("");
  }

  // 用户 m19461 第 4 条：周末和法定节假日给柱图垫一层底色，一眼能看出「这天是休息日」。
  // 日期取自国务院办公厅的放假通知（2025 国办发明电〔2024〕12号、2026 〔2025〕7号、2027 〔2026〕10号），
  // 调休上班的那几天单独列出来，优先判成工作日（不然「补班」那天会被画成周末）。
  var PRICING_HOLIDAY_SPEC =
    "2025:01-01,01-28~02-04,04-04~04-06,05-01~05-05,05-31~06-02,10-01~10-08;" +
    "2026:01-01~01-03,02-15~02-23,04-04~04-06,05-01~05-05,06-19~06-21,09-25~09-27,10-01~10-07;" +
    "2027:01-01~01-03,02-05~02-13,04-03~04-05,05-01~05-05,06-09,09-15,10-01~10-07";
  var PRICING_WORKDAY_SPEC =
    "2025:01-26,02-08,04-27,09-28,10-11;" +
    "2026:01-04,02-14,02-28,05-09,09-20,10-10;" +
    "2027:01-31,02-14,05-08,09-26,10-09";
  function pricingDaySet(spec){
    var out = {};
    var p2 = function(n){ return (n < 10 ? "0" : "") + n; };
    String(spec || "").split(";").forEach(function(part){
      var seg = part.split(":");
      if(seg.length !== 2){ return; }
      var yr = seg[0].replace(/\s+/g, "");
      if(!/^\d{4}$/.test(yr)){ return; }
      seg[1].split(",").forEach(function(item){
        var it = item.replace(/\s+/g, "");
        if(!it){ return; }
        var rg = it.split("~");
        var a = rg[0], b = rg[1] || rg[0];
        if(!/^\d{2}-\d{2}$/.test(a) || !/^\d{2}-\d{2}$/.test(b)){ return; }
        var d = new Date(Number(yr), Number(a.slice(0, 2)) - 1, Number(a.slice(3, 5)));
        var end = new Date(Number(yr), Number(b.slice(0, 2)) - 1, Number(b.slice(3, 5)));
        // 上限 40 天：写错成跨年区间也不会死循环。
        for(var guard = 0; guard < 40 && d.getTime() <= end.getTime(); guard++){
          out[yr + "-" + p2(d.getMonth() + 1) + "-" + p2(d.getDate())] = 1;
          d.setDate(d.getDate() + 1);
        }
      });
    });
    return out;
  }
  var PRICING_HOLIDAY_SET = pricingDaySet(PRICING_HOLIDAY_SPEC);
  var PRICING_WORKDAY_SET = pricingDaySet(PRICING_WORKDAY_SPEC);
  // 返回 "holiday" / "weekend" / ""（工作日）。key 是后端给的 ISO 日期，别的格式一律当工作日。
  function pricingDayKind(key){
    var k = String(key == null ? "" : key);
    if(!/^\d{4}-\d{2}-\d{2}$/.test(k)){ return ""; }
    if(PRICING_WORKDAY_SET[k]){ return ""; }
    if(PRICING_HOLIDAY_SET[k]){ return "holiday"; }
    var wd = new Date(Number(k.slice(0, 4)), Number(k.slice(5, 7)) - 1, Number(k.slice(8, 10))).getDay();
    return (wd === 0 || wd === 6) ? "weekend" : "";
  }
  // 用户 m20864 图2：日历格要用「节假日 / 周末 / 调休补班」三种标记，比柱图多一个「补班」。
  // 补班那天在柱图里按工作日画（不垫底色），在日历里给个描边，免得看着像漏标。
  function pricingDayMark(key){
    var k = String(key == null ? "" : key);
    if(!/^\d{4}-\d{2}-\d{2}$/.test(k)){ return ""; }
    if(PRICING_WORKDAY_SET[k]){ return "workday"; }
    if(PRICING_HOLIDAY_SET[k]){ return "holiday"; }
    var wd = new Date(Number(k.slice(0, 4)), Number(k.slice(5, 7)) - 1, Number(k.slice(8, 10))).getDay();
    return (wd === 0 || wd === 6) ? "weekend" : "";
  }
  // 用户 m30814：柱图两侧垫的天要按「真正画出来的那几天」算，不能按整个窗口算——
  // 左垫的那几天是窗口里被拟合裁掉的前几天，拟合本身也得能在 paint 里对同一批点再算一遍。
  // 左右轴宽和柱宽上限是柱图的固定几何，抽成常量给两边复用，改一处就同步。
  var PRICING_PAD_L = 62, PRICING_PAD_R = 66;
  var PRICING_BAR_MAX_W = 38, PRICING_DAY_GAP = 14;
  // 用户 m282 图3：右边留出一个柱位多一点的空档——今天那根柱子不再压在渐隐带上被淡化。
  var PRICING_RIGHT_GAP = 60;
  // 每一天要画几根柱：分项模式跳过图例里点掉的类，简化模式只剩一根合计柱。
  function pricingLiveCounts(list, ser){
    return list.map(function(p){
      return ser.filter(function(s){ return barParts(p, s).tok > 0; }).length;
    });
  }
  // 从最后一天往前按「柱宽 + 天缝」铺满绘图区，返回真正画出来的第一天下标（0 = 整段都画）。
  // 和画图时那段拟合逐字等价，单独拎出来是为了 paint 里能算同一件事。
  function pricingBarFitFrom(counts, plotW){
    // 用户 m282 图3：拟合仍按整幅宽算，画几天不因为右边留白而少一天；
    // 留白只在下面定柱宽和摆放位置时扣掉（pricingContentLeft）。
    var fitFrom = counts.length - 1, fitW = 0;
    for(var fi = counts.length - 1; fi >= 0; fi--){
      var fw = counts[fi] * PRICING_BAR_MAX_W + (fi < counts.length - 1 ? PRICING_DAY_GAP : 0);
      if(fi < counts.length - 1 && fitW + fw > plotW){ break; }
      fitW += fw;
      fitFrom = fi;
    }
    return Math.max(0, fitFrom);
  }
  // 用户 m282 图3：柱子整块摆在哪。居中不变，但右边至少空出 PRICING_RIGHT_GAP，
  // 今天那根柱子不会贴到渐隐带上；内容再宽也只贴左框，不会越过右边留白。
  function pricingContentLeft(plotW, padL, contentW){
    var center = (plotW - contentW) / 2;
    var limit = plotW - PRICING_RIGHT_GAP - contentW;
    return padL + Math.max(0, Math.min(center, limit));
  }
  // 用户 m282 图3：渐隐带占绘图区的比例。右侧按留白收窄，柱子整根落在渐隐带外面。
  function pricingFadeFrac(plotW, px){
    return Math.min(0.2, Math.max(0, px) / Math.max(1, plotW));
  }

  function pricingBarChartHtml(width){
    var d = pricingTrend;
    // 用户 m15463：标题那行日期按「真正画出来的第一天」写，先清掉上一帧的值。
    pricingDrawnStartLabel = "";
    if(!d) return "<div class='pchart-empty'>正在统计…</div>";
    if(d.error) return "<div class='pchart-empty'>图表读取失败：" + esc(d.error) + "</div>";
    var pts = d.points || [];
    if(!pts.length) return "<div class='pchart-empty'>这段时间还没有用量。</div>";
    // 用户 m21274：图再大一点；左右两根轴都要留够地方放刻度。
    var W = Math.max(520, Math.round(width || 900)), H = 440;
    var padL = PRICING_PAD_L, padR = PRICING_PAD_R, padT = 34, padB = 38;
    var plotW = W - padL - padR, plotH = H - padT - padB;
    // 用户第 ⑦ 条：要画哪几根柱子先定下来（简化模式一根合计，分项模式跳过图例里点掉的类）。
    var series = barSeries();
    // 用户 m15463：柱子回到原来的宽度（38px 上限），不再为了铺满把柱子拉宽；
    // 用户 m15463：柱子回到 38px 上限，宽度不够就少画前几天——这是「默认」那个可滚窗口的规矩。
    // 用户 m20864 图3/图4：本周 / 上周 / 本月 / 上月 / 自定义是不可滚的固定区间，不能切片——
    // 整段要么拉伸柱子和天缝铺满窗口（图3），要么整段换成一天一根合计柱的自动简化（图4 本月）。
    var DAY_GAP = PRICING_DAY_GAP, BAR_MAX_W = PRICING_BAR_MAX_W, BAR_W_FIX_MAX = 96, GAP_FIX_MAX = 44, BAR_W_MIN = 12;
    var fixedRange = !pricingWinScrollable();
    var countLive = pricingLiveCounts;
    var liveTotalOf = function(list){ var t = 0; list.forEach(function(n){ t += n; }); return t; };
    var effMode = barMode();
    var liveCounts = countLive(pts, series);
    var autoSimple = false;
    if(fixedRange){
      var fixGapAll = DAY_GAP * Math.max(0, pts.length - 1);
      var fixLive = liveTotalOf(liveCounts);
      // 图 1/2：固定区间分项太挤时先尝试降到 3 柱简化模式，实在挤不下再降到 1 柱极简。
      if(effMode === "detail" && fixLive > 0 && (pts.length >= 20 && fixLive > pts.length * 3 || (plotW - fixGapAll) / fixLive < BAR_W_MIN)){
        var simpSer = barSeriesForMode("simple");
        var simpCounts = countLive(pts, simpSer);
        var simpLive = liveTotalOf(simpCounts);
        if(simpLive > 0 && (plotW - fixGapAll) / simpLive >= BAR_W_MIN){
          series = simpSer; liveCounts = simpCounts; effMode = "simple"; autoSimple = true;
        }else{
          series = barSeriesForMode("minimal"); liveCounts = countLive(pts, series); effMode = "minimal"; autoSimple = true;
        }
      }else if(effMode === "simple" && fixLive > 0 && (plotW - fixGapAll) / fixLive < BAR_W_MIN){
        series = barSeriesForMode("minimal"); liveCounts = countLive(pts, series); effMode = "minimal"; autoSimple = true;
      }
    }
    pricingBarAutoSimple = autoSimple;
    pricingBarEffMode = effMode;
    var fitFrom = fixedRange ? 0 : pricingBarFitFrom(liveCounts, plotW);
    var prevPtOverride = null;
    if(fitFrom > 0){
      var pv = pts[fitFrom - 1], pvTok = 0;
      series.forEach(function(s){ pvTok += barParts(pv, s).tok; });
      prevPtOverride = pvTok > 0 ? { tokens: pvTok, cost: Number(pv.cost) || 0 } : null;
      pts = pts.slice(fitFrom);
      liveCounts = liveCounts.slice(fitFrom);
    }
    pricingDrawnDays = pts.length;
    pricingDrawnStartLabel = pts.length ? (pts[0].label || "") : "";
    var tokMax = 0, dayMax = 0, costMax = 0, tokTotal = 0, costTotal = 0;
    pts.forEach(function(p){
      // 用户 m23442：峰值看的是「这一天几根柱子加起来」最高的那天，不是最高的那一根柱子。
      var daySum = 0;
      series.forEach(function(s){ var tv = barParts(p, s).tok; daySum += tv; tokMax = Math.max(tokMax, tv); tokTotal += tv; });
      if(daySum > dayMax) dayMax = daySum;
      var pv = Number(p.cost) || 0;
      costMax = Math.max(costMax, pv);
      costTotal += pv;
    });
    // 用户 m29889：左轴固定 1M 一段，顶 = 最高的那根柱子向上取整到 1M 再多 0.3M。
    // 多出来的 0.3M 只是给柱顶数字留位置，本身不画刻度（用户 m29908 第 1 条）。
    var tokTop = tokMax > 0 ? Math.ceil(tokMax / 1e6) * 1e6 + 0.3e6 : 1e6;
    // 右轴固定 0.25 一段，顶 = 当天最高花费向上一档取整。
    var costTop = costMax > 0 ? Math.floor(costMax / 0.25) * 0.25 + 0.25 : 0.25;
    // 用户 m14767 第 ⑤ 条：右轴顶刻度要和左轴顶刻度落在同一高度。
    // 左轴顶刻度是最后一个整 M（tokTop 上面那 0.3M 只是给柱顶数字留位置，不画刻度），
    // 所以右轴按同样的「余量比例」放大：costScale = costTop * tokTop / 左轴顶刻度。
    // 这样两根轴的顶刻度永远对齐，数据换了也不会错位。
    // 刻度标签还是按 costTop 画整齐的 0.25 一档，不会冒出 0.15 这种零碎数。
    var leftTopTick = Math.max(0, Math.ceil(tokTop / 1e6) - 1) * 1e6;
    var costScale = leftTopTick > 0 ? costTop * tokTop / leftTopTick : costTop * 1.15;
    // 用户 m14947 第 ② 条：柱子不再「每天固定占一格、组居中」——那样两根柱子的日子
    // 两边各空一大块，看着像给没数据的柱子留了位置。现在按实际根数排：全图柱子一样宽，
    // 天与天之间留固定空隙，整块内容在绘图区里居中；柱子多的一天自然占得宽。
    var liveTotal = liveTotalOf(liveCounts);
    // 静止态对称留白铺满全图（不限于非默认区间）；柱子宽度随可用空间自适应拉宽，避免四周大块留白。
    var isPanning = pricingAnimDir !== 0;
    var edgePad = isPanning ? PRICING_RIGHT_GAP : 14;
    var layoutW = Math.max(0, plotW - (isPanning ? PRICING_RIGHT_GAP : edgePad * 2));
    var gapW = DAY_GAP, bwAll = BAR_MAX_W;
    if(liveTotal > 0){
      var nGaps = Math.max(0, pts.length - 1);
      var bwCap = effMode === "minimal" ? 96 : (effMode === "simple" ? 68 : (fixedRange ? BAR_W_FIX_MAX : 48));
      var gapMax = pts.length >= 12 ? Math.max(8, Math.min(18, layoutW * 0.013)) : Math.min(GAP_FIX_MAX, 32);
      var kFit = layoutW / (liveTotal * BAR_MAX_W + DAY_GAP * nGaps);
      var bwF = BAR_MAX_W * kFit;
      var gapF = Math.min(gapMax, Math.max(6, DAY_GAP * kFit));
      if(nGaps > 0 && liveTotal * bwF + gapF * nGaps < layoutW){
        bwF = Math.min(bwCap, (layoutW - gapF * nGaps) / liveTotal);
      }else if(nGaps === 0){
        bwF = Math.min(bwCap, layoutW / liveTotal);
      }
      if(bwF > bwCap){
        bwF = bwCap;
        gapF = nGaps > 0 ? Math.min(gapMax, (layoutW - liveTotal * bwF) / nGaps) : DAY_GAP;
      }
      if(nGaps > 0 && gapF < DAY_GAP){
        gapF = Math.max(6, Math.min(DAY_GAP, (layoutW - liveTotal * bwF) / nGaps));
      }
      bwAll = Math.max(3.5, bwF);
      gapW = Math.max(6, gapF);
    }
    var gapTotal = gapW * Math.max(0, pts.length - 1);
    var contentW = liveTotal * bwAll + gapTotal;
    if(contentW > layoutW && liveTotal > 0){
      bwAll = Math.max(3.5, (layoutW - gapTotal) / liveTotal);
      contentW = liveTotal * bwAll + gapTotal;
    }
    var dayX = [];
    // 静止态严格在绘图区居中，左右边距对称；翻页滑动时保留右侧留白避开渐隐带。
    var contentLeft = isPanning
      ? pricingContentLeft(plotW, padL, contentW)
      : (padL + Math.max(0, (plotW - contentW) / 2));
    var accX = contentLeft;
    for(var di = 0; di < pts.length; di++){
      var dw = liveCounts[di] * bwAll;
      dayX.push(accX + dw / 2);
      accX += dw + gapW;
    }
    // 用户 m18000：翻窗口时把「上一帧有、这一帧没有」的那几天也画进同一层，摆在可见窗口
    // 左右两侧的裁切框外。整块只有一层，滑动时不会出现两份内容，也就没有重影。
    var padLiveCount = function(p){
      return series.filter(function(s){ return barParts(p, s).tok > 0; }).length;
    };
    var padPrevX = [], padNextX = [];
    var padEdge = contentLeft - gapW;
    for(var pp = pricingPadPrev.length - 1; pp >= 0; pp--){
      var ppw = padLiveCount(pricingPadPrev[pp]) * bwAll;
      padEdge -= ppw;
      padPrevX.unshift(padEdge + ppw / 2);
      padEdge -= gapW;
    }
    padEdge = contentLeft + contentW + gapW;
    for(var pn = 0; pn < pricingPadNext.length; pn++){
      var pnw = padLiveCount(pricingPadNext[pn]) * bwAll;
      padNextX.push(padEdge + pnw / 2);
      padEdge += pnw + gapW;
    }
    var padN = pricingPadPrev.length;
    var ptsAll = pricingPadPrev.concat(pts, pricingPadNext);
    var dayXAll = padPrevX.concat(dayX, padNextX);
    // 用户 m17450：记下这一帧每天的横坐标，并拿共同日期算这一帧的真实位移。
    // 柱图按实际根数紧凑排布、整块居中，换一天以后同一天的横坐标会挪 140 多像素，
    // 平均槽宽 slot 只有 97——按 slot 平移两层就错开，看着像重影。
    var dayXMap = {};
    for(var dm = 0; dm < pts.length; dm++){ dayXMap[pts[dm].label || dm] = dayX[dm]; }
    var panDelta = 0, panHasDelta = false;
    if(pricingAnimDir && pricingPrevDayX){
      var dlt = [];
      for(var dk = 0; dk < pts.length; dk++){
        var lb = pts[dk].label || dk;
        if(pricingPrevDayX[lb] != null){ dlt.push(dayX[dk] - pricingPrevDayX[lb]); }
      }
      if(dlt.length){
        dlt.sort(function(a, b){ return a - b; });
        panDelta = dlt[Math.floor(dlt.length / 2)];
        panHasDelta = true;
      }
    }
    if(plotW > 0) pricingPrevDayX = dayXMap;
    // slot 只剩「一天平均跨多远」这一个用途：曲线两头外延、翻页动画按它走。
    var slot = plotW / pts.length;
    var dense = bwAll < 11;
    // 用户 m22178：「按周」那档的横轴是每周的周一，柱子和悬浮里补一句「那周」。
    var wk = !!(d && d.range === "week");
    // 用户 m29947：数字不再一个个翻进来——翻窗口时整块平移，只有变了的字才滚。
    var animOn = false;
    var numCls = "";
    var numDelay = function(ms){ return ""; };
    var grid = "", bars = "", dots = "", lineDots = "", labels = "", linePts = [];
    // 用户 m18000：pad 天（上一帧有、这一帧没有的那几天）单独装一组，滑完整组推出裁切框。
    var padBars = "", padDots = "", padLabels = "", padLineDots = "";
    // 用户 m19461 第 4 条：周末 / 节假日底色，跟柱子一起平移（pad 天的那块跟着 pad 组一起滑出去）。
    var bands = "", padBands = "";
    // 用户 m29889：左轴 1M 一段，网格线和刻度只画在整 M 上，顶上那 0.3M 不画。
    for(var tv = 0; tv < tokTop; tv += 1e6){
      var gy = (padT + plotH * (1 - tv / tokTop)).toFixed(1);
      grid += "<line class='pgrid' x1='" + padL + "' y1='" + gy + "' x2='" + (W - padR) + "' y2='" + gy + "'/>" +
              "<line class='ptick' x1='" + (padL - 6) + "' y1='" + gy + "' x2='" + padL + "' y2='" + gy + "'/>" +
              "<text class='pylab' x='" + (padL - 8) + "' y='" + (Number(gy) + 4).toFixed(1) + "' text-anchor='end'>" +
              esc(fmtBig(tv)) + "</text>";
    }
    // 右轴 0.25 一段，步长跟左轴对不上，所以只在自己的位置画刻度、不画网格线。
    // 一分钱花费都没有的时候，右边那根轴画出来是假的 0~1 元，只留底下的 0.00。
    for(var ci = 0; ci * 0.25 <= costTop + 1e-9; ci++){
      var cv = ci * 0.25;
      if(costMax <= 0 && cv > 0) break;
      var cy2 = (padT + plotH * (1 - cv / costScale)).toFixed(1);
      grid += "<line class='ptick' x1='" + (W - padR) + "' y1='" + cy2 + "' x2='" + (W - padR + 6) + "' y2='" + cy2 + "'/>" +
              "<text class='pylab' x='" + (W - padR + 8) + "' y='" + (Number(cy2) + 4).toFixed(1) + "' text-anchor='start'>" +
              esc(priceMoneyText(cv)) + "</text>";
    }
    // 左右两根轴线：只写数字看着像「干写」，补上轴线和刻度才像图（用户 m21592）。
    grid += "<line class='paxis' x1='" + padL + "' y1='" + padT + "' x2='" + padL + "' y2='" + (padT + plotH) + "'/>" +
            "<line class='paxis' x1='" + (W - padR) + "' y1='" + padT + "' x2='" + (W - padR) + "' y2='" + (padT + plotH) + "'/>";
    // 用户 m06021：橙色花费曲线是后画的，会正好压在柱底那两行白字上（白字压在橙线上就看不见了）。
    // 这里按「曲线在标签横向范围内的高度」判断有没有撞上：linePts 里只有前面几根柱子的点
    // （当前这根还没 push），所以当前点和下一个点要自己补；两头没有点的时候按相邻两点的斜率
    // 往外延一格，跟后面画曲线时补左右两端的做法一致。
    var curveNearPts = function(i, cx, cy){
      var cp = linePts.length ? [linePts[linePts.length - 1]] : [];
      cp.push([cx, cy]);
      // 用户 m14947 第 ② 条：每天宽度不一样了，下一个点的 x 不能再按平均槽宽推，直接用真实位置。
      var stepF = (i + 1 < ptsAll.length) ? (dayXAll[i + 1] - cx) : slot;
      var stepB = (i > 0) ? (cx - dayXAll[i - 1]) : slot;
      if(i + 1 < ptsAll.length){
        cp.push([dayXAll[i + 1], padT + plotH - plotH * (Number(ptsAll[i + 1].cost) || 0) / costScale]);
      }
      if(cp.length < 2){ return cp; }
      var c0 = cp[0], c1 = cp[1];
      var k0 = (c1[1] - c0[1]) / ((c1[0] - c0[0]) || 1);
      cp.unshift([cx - stepB, Math.max(padT, Math.min(padT + plotH, c0[1] - k0 * stepB))]);
      // 用户 m06021：最后一天要是「今天」，曲线不往右延伸，别凭空多算一段。
      var extR = i + 1 < ptsAll.length ||
        String((ptsAll[ptsAll.length - 1] || {}).label || "") !== pdShort(pdFmt(pdToday()));
      if(extR){
        var cn = cp[cp.length - 1], cm = cp[cp.length - 2];
        var kn = (cn[1] - cm[1]) / ((cn[0] - cm[0]) || 1);
        cp.push([cx + stepF * 2, Math.max(padT, Math.min(padT + plotH, cn[1] + kn * stepF))]);
      }
      return cp;
    };
    var curveHitBox = function(i, cx, cy, box){
      var cp = curveNearPts(i, cx, cy);
      if(cp.length < 2){ return false; }
      var mn = Infinity, mx = -Infinity;
      for(var q = 0; q < cp.length - 1; q++){
        var a = cp[q], b = cp[q + 1];
        if(b[0] < box.l || a[0] > box.r){ continue; }
        var x1 = Math.max(box.l, a[0]), x2 = Math.min(box.r, b[0]);
        if(x2 < x1){ continue; }
        var dy = (b[1] - a[1]) / ((b[0] - a[0]) || 1);
        var y1 = a[1] + dy * (x1 - a[0]), y2 = a[1] + dy * (x2 - a[0]);
        mn = Math.min(mn, y1, y2);
        mx = Math.max(mx, y1, y2);
      }
      // 用户 m06021：曲线有 2px 描边，Catmull-Rom 转贝塞尔还会稍微鼓出去一点，留 3px 余量。
      return mx >= box.t - 3 && mn <= box.b + 3;
    };
    // 用户 m20864 图4：合计模式一天只有一根柱，位置够，日期就全写出来；分项模式还是老规矩，
    // 隔几格写一个，免得字压在柱底那两行上。
    var simpleScale = pricingBarEffMode !== "detail";
    var step = Math.max(1, simpleScale ? Math.ceil(pts.length * 42 / Math.max(1, plotW))
                                       : Math.ceil(pts.length / 16));
    // 用户 m18000：pad 天跟可见窗口一起画，只是摆在裁切框外；vi 是它在可见窗口里的下标。
    ptsAll.forEach(function(p, i){
      var cx = dayXAll[i];
      var vi = i - padN;
      var isPad = vi < 0 || vi >= pts.length;
      var bBuf = "", dBuf = "", lBuf = "", ldBuf = "";
      // 用户 m19461 第 4 条：这天是周末或节假日就垫一条通栏底色。左右边界取相邻两天的中点，
      // 首尾各外延半个间距，相邻两块正好接上、不留缝。
      var bandBuf = "";
      var dayKind = pricingDayKind(p.key || p.label);
      if(dayKind){
        var bandL = i > 0 ? (dayXAll[i - 1] + cx) / 2
          : cx - (dayXAll.length > 1 ? (dayXAll[1] - cx) / 2 : slot / 2);
        var bandR = i + 1 < dayXAll.length ? (cx + dayXAll[i + 1]) / 2
          : cx + (i > 0 ? (cx - dayXAll[i - 1]) / 2 : slot / 2);
        bandBuf = "<rect class='pband " + (dayKind === "holiday" ? "hd" : "wk") + "' x='" + bandL.toFixed(1) +
                  "' y='" + padT + "' width='" + Math.max(1, bandR - bandL).toFixed(1) +
                  "' height='" + plotH + "'></rect>";
      }
      // 没有数据的那根柱子（比如 JEV 从来没跑过）不占位置：留着空档会看成「柱子之间有缝」。
      var live = series.filter(function(s){ return barParts(p, s).tok > 0; });
      var bw = bwAll;
      var groupW = live.length * bw;
      var x0 = cx - groupW / 2;
      var tallest = 0, tallestK = "";
      live.forEach(function(s){ var tv = barParts(p, s).tok; if(tv > tallest){ tallest = tv; tallestK = s.key; } });
      var cost = Number(p.cost) || 0;
      var cy = padT + plotH - plotH * cost / costScale;
      // 用户 m22009：总价标签永远贴着点（不挪位置），柱子上的钱跟它撞上就不写——悬浮里还有，
      // 免得同一小块地方挤两个数，也免得总价被推到离点老远的地方。
      var costLabTxt = priceMoneyText(cost);
      var costLabW = costLabTxt.length * 6.8 + 4;
      var costLabTop = cy - 9 - 13, costLabBot = cy - 9 + 3;
      // 用户 m23216：柱底的字跟着每根柱子走（自己的 token + 自己的命中率），不再写当天合计。
      var pinHtml = "", pinRects = [];
      var labCand = [];
      live.forEach(function(s, j){
        var kb = barParts(p, s);
        var v = kb.tok;
        var x = x0 + j * bw;
        var h = Math.max(1.5, plotH * v / tokTop);
        var y = padT + plotH - h;
        // 自下而上：命中输入（最深）→ 未命中输入（次深）→ 输出（最浅），整根柱子包在一个 <g> 里统一点击/悬停。
        var segCol = s.seg || fnSegFromColor(s.color);
        var segUnc = Math.max(0, kb.input - kb.cached);
        var segs = [
          { key: "cached", n: kb.cached },
          { key: "input", n: segUnc },
          { key: "output", n: kb.output }
        ];
        var liveSegs = segs.filter(function(sg){ return sg.n > 0; });
        if(!liveSegs.length){ liveSegs = [{ key: "input", n: v || 1 }]; }
        var segSum = 0;
        liveSegs.forEach(function(sg){ segSum += sg.n; });
        if(segSum <= 0){ segSum = v || 1; }
        var accH = 0;
        var canClickCol = !isPad && pricingBarEffMode !== "detail";
        var colGrp = s.all ? "all" : (s.group || "all");
        var origDayIdx = fitFrom + vi;
        var colKey = String(p.key || p.label || "");
        bBuf += canClickCol
          ? "<g class='pbar-col' data-dayidx='" + origDayIdx + "' data-daykey='" + esc(colKey) + "' data-bargroup='" + esc(colGrp) + "' role='button' aria-label='" + esc((p.label || "") + " " + s.label + " 明细") + "'>"
          : "<g class='pbar-col-static'>";
        liveSegs.forEach(function(sg, si){
          var sh = h * sg.n / segSum;
          var sy = padT + plotH - accH - sh;
          var isTop = si === liveSegs.length - 1;
          var segFill = segCol[sg.key] || s.color;
          var drawH = isTop ? sh : (sh + 0.35);
          var topR = Math.min(2.5, bw / 4, sh / 2);
          if(isTop && sh >= 3 && topR >= 0.6){
            bBuf += "<path class='pbar' d='" + barTopPath(x, sy, bw, drawH, topR) + "' fill='" + segFill + "'></path>";
          }else{
            bBuf += "<rect class='pbar' x='" + x.toFixed(1) + "' y='" + sy.toFixed(1) + "' width='" + bw.toFixed(1) +
                    "' height='" + drawH.toFixed(1) + "' fill='" + segFill + "'></rect>";
          }
          accH += sh;
        });
        bBuf += "</g>";
        // 用户 m23216：这根柱子自己的 token 和自己的命中率，横着写在这根柱子底部。
        // 柱子太窄、两行字放不下就不写（窄的时候柱顶还有钱，悬浮里也还有数）。
        var moneyInPin = false;
        if(v > 0){
          // 命中率 = 命中 / 总输入，跟价目表「缓存命中率」那一列同口径（用户 m23442：之前算得不对）。
          var pHit = kb.cached;
          var pIn = kb.input;
          var pL1 = fmtBig(v);
          var pL2 = (pIn > 0 ? Math.min(100, pHit * 100 / pIn) : 0).toFixed(1) + "%";
          // labTextWidth 是按 11px 的柱顶金额估的，这两行更小，量出来大概八折。
          var pW = Math.max(labTextWidth(pL1), labTextWidth(pL2)) * 0.8;
          // 用户 m29560 第 5 条：门槛从 30px 降到 25px——两行字本身只要 25px，
          // 11-14 那根回复柱 27px 高，以前正好被挡掉，看着像「那天没数据」。
          // 但 27px 的柱子塞 12px 两行字会顶出柱顶（白字压到卡片底色上就看不见了），
          // 所以矮柱子换成 10.5 / 9.5px 的紧凑版，整块字仍然落在柱子里面。
          var pinSm = h < 30;
          var pCx = x + bw / 2;
          // 用户 m06021：柱内标签被曲线压住时改走柱顶那套（pinTop），pinCurve 记一下是从曲线挪上来的。
          var pinTop = false, pinCurve = false;
          if(pW <= bw - 1 && h >= (pinSm ? 22 : 25)){
            var pY = padT + plotH - (pinSm ? 16 : 18);
            var pGap = pinSm ? 10 : 12;
            var pBox = { l: pCx - pW / 2 - 1, r: pCx + pW / 2 + 1, t: pY - (pinSm ? 9 : 11), b: pY + (pinSm ? 13 : 14) };
            var pClash = cost > 0 && pBox.r > cx - costLabW / 2 - 2 && pBox.l < cx + costLabW / 2 + 2 &&
                         pBox.b > costLabTop - 2 && pBox.t < costLabBot + 2;
            // 用户 m06021：曲线从标签框里穿过去就当作碰撞，不在柱里写了，改浮到柱顶上方。
            var pCurve = !pClash && curveHitBox(i, cx, cy, pBox);
            if(!pClash && !pCurve){
              pinRects.push(pBox);
              var pinCls = pinSm ? " pinlab-sm" : "";
              pinHtml += "<text class='pinlab" + pinCls + numCls + "' x='" + pCx.toFixed(1) + "' y='" + pY.toFixed(1) +
                         "' style='" + numDelay(i * 14 + j * 26) + "' text-anchor='middle'>" +
                         esc(pL1) + "</text>" +
                         "<text class='pinlab pinlab2" + pinCls + numCls + "' x='" + pCx.toFixed(1) + "' y='" + (pY + pGap).toFixed(1) +
                         "' style='" + numDelay(i * 14 + j * 26 + 40) + "' text-anchor='middle'>" +
                         esc(pL2) + "</text>";
            }else if(pCurve || pClash){
              // 用户 m11919：撞上总价标签时以前什么都不画——11-18 那天花费只有 0.01，
              // 总价标签正好落在柱底，两根柱子的 token 和命中率全被吞掉，图上只剩钱。
              // 撞总价和撞曲线一样，都抬到柱顶去写（pinCurve 让它在柱顶再躲一次总价）。
              pinTop = true;
              pinCurve = true;
            }
          }else if(pW <= bw - 1){
            pinTop = true;
          }
          if(pinTop){
            // 用户 m02330：柱子矮到两行字塞不进去（JEV 那根常常只有一两像素高），以前的处理是
            // 干脆不写，于是那根柱子上永远没有数字。现在挪到柱子顶上写，字换成正文色
            // （柱子外面是卡片底色，白字贴上去看不见）。
            // 用户 m02722：顶出去以后按「价格 / 用量 / 命中」从上往下排，钱在最上面。
            // 用户 m03497：整摞贴着柱顶，跟常规价格标签一样只留 4px 空隙，不再悬在半空。
            var pGapO = 11;
            var kLabO = barCostLabel(kb);
            var moneyO = (!dense || s.key === tallestK);
            var pBoxW = Math.max(pW, moneyO ? labTextWidth(kLabO) * 0.95 : 0);
            var pYo = y - 15;
            // 用户 m06021：被曲线压下来的时候，柱顶上方常常正好是总价标签——把这两行再抬到总价标签
            // 上面去，别把字藏掉（pBoxO 底边是 pYo + 13，这里留 2px 空隙）；抬完要是顶到绘图区上边，
            // 就贴着 padT 放，不画到轴外面。
            if(pinCurve){
              var pBoxT = { l: pCx - pBoxW / 2 - 1, r: pCx + pBoxW / 2 + 1, t: moneyO ? pYo - 22 : pYo - 10, b: pYo + pGapO + 2 };
              if(cost > 0 && pBoxT.r > cx - costLabW / 2 - 2 && pBoxT.l < cx + costLabW / 2 + 2 &&
                 pBoxT.b > costLabTop - 2 && pBoxT.t < costLabBot + 2){
                pYo = costLabTop - 17;
              }
              pYo = Math.max(pYo, padT + (moneyO ? 24 : 12));
            }
            var pBoxO = { l: pCx - pBoxW / 2 - 1, r: pCx + pBoxW / 2 + 1, t: moneyO ? pYo - 22 : pYo - 10, b: pYo + pGapO + 2 };
            var pClashO = cost > 0 && pBoxO.r > cx - costLabW / 2 - 2 && pBoxO.l < cx + costLabW / 2 + 2 &&
                          pBoxO.b > costLabTop - 2 && pBoxO.t < costLabBot + 2;
            // 用户 m14947 第 ③ 条：钱跟当天总价一样也照写，真撞上总价标签才把这一行让掉，
            // 下面那两行 token / 命中率还是要写。
            if(pClashO && moneyO){
              moneyO = false;
              pBoxW = pW;
              pBoxO = { l: pCx - pBoxW / 2 - 1, r: pCx + pBoxW / 2 + 1, t: pYo - 10, b: pYo + pGapO + 2 };
              pClashO = cost > 0 && pBoxO.r > cx - costLabW / 2 - 2 && pBoxO.l < cx + costLabW / 2 + 2 &&
                        pBoxO.b > costLabTop - 2 && pBoxO.t < costLabBot + 2;
            }
            if(!pClashO && pBoxO.t >= padT + 2){
              pinRects.push(pBoxO);
              if(moneyO){
                moneyInPin = true;
                pinHtml += "<text class='pval" + numCls + "' x='" + pCx.toFixed(1) + "' y='" + (pYo - 12).toFixed(1) +
                           "' style='fill:" + (s.color || "var(--muted)") + ";" + numDelay(i * 14 + j * 26) + "' text-anchor='middle'>" +
                           esc(kLabO) + "</text>";
              }
              pinHtml += "<text class='pinlab pinlab-sm pinlab-out" + numCls + "' x='" + pCx.toFixed(1) + "' y='" + pYo.toFixed(1) +
                         "' style='" + numDelay(i * 14 + j * 26) + "' text-anchor='middle'>" +
                         esc(pL1) + "</text>" +
                         "<text class='pinlab pinlab2 pinlab-sm pinlab-out" + numCls + "' x='" + pCx.toFixed(1) + "' y='" + (pYo + pGapO).toFixed(1) +
                         "' style='" + numDelay(i * 14 + j * 26 + 40) + "' text-anchor='middle'>" +
                         esc(pL2) + "</text>";
            }
          }
        }
        // 用户 m22126：柱子顶上的钱横排写一行，不再竖着——竖排读起来费劲。
        // 用户 m22009：写在柱子「外面、正上方」，不压进柱子里面。
        if(!moneyInPin && (!dense || s.key === tallestK)){
          // 用户 m14947 第 ③ 条：钱跟当天总价一样也照写——只要曲线和总价标签没挡住，
          // 每根柱子各写各的，不再因为「同一个数字写两遍」就吞掉。
          labCand.push({ txt: barCostLabel(kb), cx: x + bw / 2, top: y - 4, col: s.color });
        }
      });
      // 用户 m22009：总价标签永远贴着点；柱子上的钱要是撞上总价、或撞上隔壁那根柱子的钱，
      // 就只留高的那根（撞掉的那根悬浮里还能看到）。
      var labHtml = "", labRects = [];
      pinRects.forEach(function(b){ labRects.push(b); });
      labCand.sort(function(a, b){ return a.top - b.top; }).forEach(function(c){
        var w = labTextWidth(c.txt);
        var boxAt = function(top){ return { l: c.cx - w / 2, r: c.cx + w / 2, t: top - 11, b: top }; };
        var clash = function(box){
          if(cost > 0 && box.r > cx - costLabW / 2 - 2 && box.l < cx + costLabW / 2 + 2 &&
             box.b > costLabTop - 2 && box.t < costLabBot + 2){ return true; }
          for(var m = 0; m < labRects.length; m++){
            var o = labRects[m];
            if(box.r > o.l - 2 && box.l < o.r + 2 && box.b > o.t - 2 && box.t < o.b + 2){ return true; }
          }
          return false;
        };
        // 用户 m14947 第 ③ 条：钱跟当天总价一样也照写；曲线只是擦到字框边角时，
        // 把字往上抬几像素让开（最多 20px），别整条不写。
        var top = c.top, box = boxAt(top), ok = false;
        for(var lift = 0; lift <= 20; lift += 4){
          var t2 = c.top - lift, b2 = boxAt(t2);
          if(b2.t < padT + 2){ break; }
          if(clash(b2) || curveHitBox(i, cx, cy, b2)){ continue; }
          top = t2; box = b2; ok = true; break;
        }
        if(!ok){ return; }
        labRects.push(box);
        labHtml += "<text class='pval" + numCls + "' x='" + c.cx.toFixed(1) + "' y='" + top.toFixed(1) +
                   "' style='fill:" + (c.col || "var(--muted)") + ";" + numDelay(i * 14) + "' text-anchor='middle'>" +
                   esc(c.txt) + "</text>";
      });
      linePts.push([cx, cy]);
      ldBuf += "<circle class='pdot' cx='" + cx.toFixed(1) + "' cy='" + cy.toFixed(1) + "' r='2.6'>" +
              "</circle>";
      // 用户 m21274：价格标签永远在点上方，不再上下错开。
      // 用户 m22009：数字压在柱子或折线上就糊成一片，描一圈卡片底色的边（CSS 里 paint-order:stroke）。
      if(cost > 0){
        ldBuf += "<text class='pcost" + numCls + "' x='" + cx.toFixed(1) + "' y='" + (cy - 9).toFixed(1) +
                "' style='" + numDelay(i * 14) + "' text-anchor='middle'>" +
                esc(priceMoneyText(cost)) + "</text>";
      }
      // 用户 m22009：柱顶金额在折线之后画，压在折线上也读得清。
      dBuf += labHtml + pinHtml;
      if(vi < 0 || vi >= pts.length || vi % step === 0 || vi === pts.length - 1){
        lBuf += "<text class='pxlab" + numCls + "' x='" + cx.toFixed(1) + "' y='" + (H - 11) +
                  "' style='" + numDelay(i * 14) + "' text-anchor='middle'>" + esc(p.label) + "</text>";
      }
      if(isPad){ padBands += bandBuf; padBars += bBuf; padDots += dBuf; padLabels += lBuf; padLineDots += ldBuf; }
      else { bands += bandBuf; bars += bBuf; dots += dBuf; labels += lBuf; lineDots += ldBuf; }
    });
    // 用户 m29560 第 4 条：曲线两头都延伸到图的左右边缘，但最新那天不延伸（不画到未来）。
    // 用户 m08731：翻窗口时整块最多滑两格，线只伸到边缘的话，滑到一半两头就断在裁切框里——
    // 按这次要滑的距离再多伸出去，滑到边上时线头正好接上。
    // 用户 m32065：这一帧动画从哪儿滑到哪儿先算出来——曲线两头的外延要用它。
    var panShift = panHasDelta ? panDelta : (pricingAnimDir > 0 ? -slot : slot);
    var panPx = pricingAnimDir ? (pricingPanFrom || 0) - panShift : 0;
    var panExtra = pricingPanLineExtra(panPx, panHasDelta, slot);
    var linePts2 = linePts.slice();
    // 静止态只在当前展示范围内画折线（不再连到上月最后一天或向右侧外延）；
    // 仅在滚轮翻页动画期间才延伸线头衔接划入/划出的日子。
    if(isPanning && !fixedRange && linePts2.length > 1){
      var clampY = function(y){ return Math.max(padT, Math.min(padT + plotH, y)); };
      var lx = padL - panExtra.left;
      var costY = function(c){ return clampY(padT + plotH - plotH * (Number(c) || 0) / costScale); };
      var prevPt = padN > 0 ? null : (fitFrom > 0 ? prevPtOverride : ((d.prev && Number(d.prev.tokens) > 0) ? d.prev : null));
      var la = linePts2[0], lb = linePts2[1];
      var lk = (lb[1] - la[1]) / ((lb[0] - la[0]) || 1);
      if(prevPt){
        var px = la[0] - slot, py = costY(prevPt.cost);
        linePts2.unshift([px, py]);
        if(lx < px){
          var pk = (la[1] - py) / ((la[0] - px) || 1);
          linePts2.unshift([lx, clampY(py + pk * (lx - px))]);
        }
      }else{
        linePts2.unshift([lx, clampY(la[1] + lk * (lx - la[0]))]);
      }
      var lastLab = String((pts[pts.length - 1] || {}).label || "");
      if(lastLab !== pdShort(pdFmt(pdToday()))){
        var rx = W - padR + panExtra.right;
        var nextPt = pricingPadNext.length > 0 ? null : ((d.next && Number(d.next.tokens) > 0) ? d.next : null);
        var ra = linePts2[linePts2.length - 2], rb = linePts2[linePts2.length - 1];
        var rk = (rb[1] - ra[1]) / ((rb[0] - ra[0]) || 1);
        if(nextPt){
          var nx = rb[0] + slot, ny = costY(nextPt.cost);
          linePts2.push([nx, ny]);
          if(rx > nx){
            var nk = (ny - rb[1]) / ((nx - rb[0]) || 1);
            linePts2.push([rx, clampY(ny + nk * (rx - nx))]);
          }
        }else{
          linePts2.push([rx, clampY(rb[1] + rk * (rx - rb[0]))]);
        }
      }
    }
    // 用户 m20864 图5：留下这一帧每个点的日期和纵坐标，换量程时按日期配对算升降幅度
    // （翻页那一帧会带上窗口外的 pad 天，前后长度对不上，只能按日期配）。
    pricingLineYPrev = { labels: pts.map(function(p){ return String(p.label || ""); }),
                         ys: linePts.map(function(p){ return p[1]; }) };
    var line = linePts2.length > 1 ? "<path class='pline' d='" + smoothLinePath(linePts2, padT, padT + plotH) + "'/>" : "";
    // 用户第 ⑦ 条：图例点一下隐藏那一类柱子（再点回来），隐藏的加 .off 变淡。
    // 简化模式只有一根合计柱，图例也只留「合计」+「花费（右轴）」。
    var hidKeys = barHiddenKeys();
    var legend = "<div class='pbar-legend'>" +
      (pricingBarEffMode === "minimal"
        ? "<span class='pbl'><i class='pbl-s' style='background:" + BAR_SIMPLE_COLOR + "'></i>合计</span>" +
          "<span class='pbl pbl-hint'>点柱看明细</span>"
        : pricingBarEffMode === "simple"
          ? "<span class='pbl'><i class='pbl-s' style='background:#3b82f6'></i>决策</span>" +
            "<span class='pbl'><i class='pbl-s' style='background:#10b981'></i>回复（含子代理）</span>" +
            "<span class='pbl'><i class='pbl-s' style='background:#ec4899'></i>插件</span>" +
            "<span class='pbl pbl-hint'>点柱看明细</span>"
        : FN_KEYS.map(function(k){
            var off = hidKeys.indexOf(k) >= 0;
            return "<span class='pbl" + (off ? " off" : "") + "' data-fnkey='" + esc(k) + "' title='点一下隐藏 / 显示'>" +
              "<i class='pbl-s' style='background:" + FN_COLORS[k] + "'></i>" + esc(FN_LABELS[k]) + "</span>";
          }).join("")) +
      "<span class='pbl-sep'></span>" +
      "<span class='pbl pbl-seg-tip' title='每根柱子自下而上：最深=命中输入，次深=未命中输入，最浅=输出'>" +
        "<i class='pbl-stack'></i>深→浅：命中 / 未命中 / 输出</span>" +
      "<span class='pbl-sep'></span>" +
      "<span class='pbl'><i class='pbl-l'></i>花费（右轴）</span>" +
      "<span class='pbl-sep'></span>" +
      "<span class='pbl'><i class='pbl-s wk'></i>周末</span>" +
      "<span class='pbl'><i class='pbl-s hd'></i>节假日</span>" +
      "</div>";
    // 用户 m29947：翻窗口改成整块平移——坐标轴和网格不动，只有柱子和横轴日期滑。
    // 用户 m18000：只平移一层。上一帧有、这一帧没有的那几天已经垫在裁切框外（见上面的 pad 天），
    // 所以滑动过程中任何时刻画面都是完整的一层，不会出现两份内容。
    // 平移距离用「共同日期在上一帧和这一帧的横坐标差」的中位数（panDelta），不用平均槽宽 slot：
    // 柱子按实际根数紧凑排布、整块居中，换一天以后同一天的横坐标会挪 140 多像素（slot 只有 97）。
    // 用户 m18000：只平移一层——新内容从「上一帧的位置」滑到 0，pad 天正好从裁切框外补进来。
    pricingPanPx = panPx;
    // 用户 m18000：滚得越远走得越久（可以比单格快一点，但不能一瞬就到）。
    // 用户 m20864 图5：每格固定 130ms 匀速滑。原来按「走了几天＋实际位移」算时长，
    // 每段都先快后慢，连着滚几格就是一顿一顿的；现在每段等速，首尾相接整体也就匀速了。
    // 用户 m32065：时长仍按「这一批走了几天」算（130ms 一天，封顶 560ms），但「几天」要把
    // 「上一段没走完的一截」也折进去——被打断时这一段位移是「剩下一截 + 新的一批」，
    // 时长只按新的一批算就会突然快 1.6 倍（看着一冲一顿）。按像素折成等效天数，整段等速。
    var panDays = Math.max(1, Math.abs(pricingPanDays || 1));
    if(slot > 0){
      var panSpanDays = Math.ceil(Math.abs(panPx) / slot);
      if(panSpanDays > panDays) panDays = panSpanDays;
    }
    var panDur = pricingAnimDir ? Math.round(Math.min(560, 130 * panDays)) : 0;
    pricingPanDurMs = panDur;
    // 用户 m32065 实机（1920×1080）：后台缓存刷新若在这段动画里重画，会把 .pplot 的 .pan 整段换掉，
    // 正在走的位移瞬间归零（实测动画走到 162px 时被摘掉）。记一个「动画结束时间」，刷新回来先等它走完。
    pricingPanUntil = panDur > 0 ? Date.now() + panDur + 40 : 0;
    var panStyle = pricingAnimDir ? " style='--pdx:" + panPx.toFixed(1) + "px;--pdur:" + panDur + "ms'" : "";
    var plotCls = pricingAnimDir ? "pplot pan" : "pplot";
    // 用户 m18000：pad 天是「离开窗口」的那几天，滑完要整组推出裁切框，不然边上会留半根柱子。
    var padExit = 0;
    if(pricingPadNext.length || pricingPadPrev.length) padExit = pricingPadExit(contentLeft, contentW, gapW, W, padL, padR,
      pricingPadNext.length > 0, pricingPadPrev.length > 0);
    var padGroup = (padBars || padDots || padLabels || padLineDots)
      ? "<g class='ppad' style='--pdx:" + padExit.toFixed(1) + "px;--pdur:" + panDur + "ms'>" +
        padBands + padBars + padLineDots + padDots + padLabels + "</g>"
      : "";
    // 滚轮只在这块里翻图（左右两根轴之间），轴外面滚的是整页。
    pricingGeom = { W: W, padL: padL, padR: padR, padT: padT, plotH: plotH, slot: slot, n: pts.length };
    // 用户 m30335：平移时把绘图区左右裁掉，滑出去的柱子不会压到两侧刻度上。
    // 裁切放在不动的外层 <g> 上，内层平移时裁切框跟着走就白裁了。
    // 用户 m19461 第 4 条：左右两侧淡出——滚到边上的柱子直接消失太突兀，用一层遮罩把
    // 绘图区两端各 46px 渐隐掉。遮罩只盖绘图内容，两根轴和刻度在裁切框外面，不受影响。
    // 用户 m20864 图5：渐隐带从 46px 加宽到 72px，柱子滑到边上有一段看得见的淡出，而不是到边就没了。
    var fadeF = isPanning ? pricingFadeFrac(plotW, 72) : 0;
    var fadeR = isPanning ? Math.min(fadeF, pricingFadeFrac(plotW, PRICING_RIGHT_GAP - 8)) : 0;
    var clip = "<defs><clipPath id='pclip'><rect x='" + padL + "' y='0' width='" + (W - padL - padR) +
               "' height='" + H + "'/></clipPath>" +
               (isPanning
                 ? "<linearGradient id='pfadeg' x1='0' y1='0' x2='1' y2='0'>" +
                   "<stop offset='0' stop-color='#fff' stop-opacity='0'/>" +
                   "<stop offset='" + fadeF.toFixed(4) + "' stop-color='#fff' stop-opacity='1'/>" +
                   "<stop offset='" + (1 - fadeR).toFixed(4) + "' stop-color='#fff' stop-opacity='1'/>" +
                   "<stop offset='1' stop-color='#fff' stop-opacity='0'/>" +
                   "</linearGradient>" +
                   "<mask id='pfade' maskUnits='userSpaceOnUse' x='" + padL + "' y='0' width='" + (W - padL - padR) +
                   "' height='" + H + "'>" +
                   "<rect x='" + padL + "' y='0' width='" + (W - padL - padR) + "' height='" + H +
                   "' fill='url(#pfadeg)'/></mask>"
                 : "") +
               "</defs>";
    return "<svg class='pchart-svg' viewBox='0 0 " + W + " " + H + "' role='img' aria-label='按天的 token 与花费'>" +
      clip +
      "<g class='pax'>" + grid + "</g>" +
      "<g class='pclipwrap' clip-path='url(#pclip)'" + (isPanning ? " mask='url(#pfade)'" : "") + ">" +
      "<g class='" + plotCls + "'" + panStyle + ">" + padGroup + bands + bars + "<g class='plinewrap'>" + line + lineDots + "</g>" + dots + labels + "</g>" +
      "</g>" +
      // 用户 m22781：左上角除峰值再给这段的 token 总量，右上角除峰值再给这段的花费总价，跟着区间一起变。
      // 用户 m29947：这两行改成记分牌翻字，只滚变了的字。
      // 用户 m30920：峰值原来贴着图顶，跟右轴最顶那格价格文字对齐。
      // 用户 m26146 图4：改放到标题与统计图中间的空隙里（y=14，仍在绘图区上方），面板尺寸不变。
      svgRollText("peakTok", "token 峰值 " + fmtBig(dayMax) + "　总量 " + fmtBig(tokTotal),
                  padL + 6, 14, "start", "pylab") +
      svgRollText("peakCost", "花费峰值 " + priceMoneyText(costMax) + (d.currency ? " " + d.currency : "") +
                  "　总价 " + priceMoneyText(costTotal) + (d.currency ? " " + d.currency : ""),
                  W - padR - 6, 14, "end", "pylab") +
      "</svg>" + legend;
  }

  // 用户 m23442：下面三张饼各自选区间（花费占比 / Token 占比 / 调用分布），
  // 每张饼右上角点开是快捷区间 + 两个日历框。
  // 用户 m04883：改成「图在左、数据在右」，每个扇区拉一根细线连到自己那行数据。
  // 用户 m05422：线以前从饼的右沿冒出来，跟扇区对不上——第一段从弧中点直奔图例，
  // 横穿饼身的那截被不透明的饼挡住，露出来的只剩饼右边一小截。现在线画在饼上面，
  // 用户 m06437：双环看着乱、也不紧凑，改成左右两个饼——左边按功能（决策 / JEV / 回复），
  // 右边按模型，两张饼并排一行；功能图例贴左饼左边、模型图例贴右饼右边。中间不再写总数
  // （两张饼写同一个数没意义），总数挪到标题下面。
  // 用户 m06710：引线要回来、模型图例要带百分比、图例一列不能高过饼（超了换列）。
  // 饼 132，图例一行 17px；名字放不下就省略。
  // 用户 m07372：图例字号从 10px 提到 12px，饼从 126 收到 120 给右图例腾宽度。
  // 用户 m07837：饼保持 120——三张饼要并排一行，饼再大就放不下。
  // 用户 m08731：按钮收进左上角、卡顶留白压掉，饼从 120 放到 132；图例行距 20 → 17。
  // 用户 m14947 第 ① 条：两张饼中间的缝再收小一点。饼半径 58 没动，收的是框里的留白——
  // 132 的框两边各空 8px，两个框之间还有 6px，视觉上缝有 22px；框收到 124、缝收到 2px 以后是 10px。
  var PIE_BOX = 124;
  var PIE_R = 58, PIE_IR = 37;
  // 用户 m19461 图6：点饼心把这张卡放大——饼跟着放大，右侧模型图例不再封顶。
  var PIE_ZOOM_BOX = 200;
  var PIE_ZOOM_R = 96, PIE_ZOOM_IR = 62;
  var PIE_MAX_ROWS = 8;
  var PIE_ROW_H = 17;
  // 模型色要跟功能色（蓝 / 紫 / 绿）分开，不然两张饼分不清谁是谁。
  // 用户 m26146 图2：模型多达十几个，8 个色不够用，补到 12 个；详情弹窗按这个顺序逐个分配。
  var PIE_MODEL_COLORS = ["#f59e0b", "#06b6d4", "#ef4444", "#84cc16", "#ec4899", "#f97316", "#14b8a6", "#a78bfa", "#0ea5e9", "#d946ef", "#22c55e", "#7c3aed"];

  function pieRingSlices(items, sum, cx, cy, r, ir, startAng, palette){
    var ang = startAng, slices = "";
    items.forEach(function(p, i){
      var frac = sum > 0 ? p.value / sum : 0;
      var a2 = ang + frac * Math.PI * 2;
      var color = p.color || palette[i % palette.length];
      if(frac >= 0.9999){
        slices += "<circle cx='" + cx + "' cy='" + cy + "' r='" + ((r + ir) / 2) + "' fill='none' stroke='" + color +
                  "' stroke-width='" + (r - ir) + "'/>";
      }else if(frac > 0){
        slices += "<path d='" + pieArc(cx, cy, r, ir, ang, a2) + "' fill='" + color + "'/>";
      }
      ang = a2;
    });
    return slices;
  }

  // 引线：从扇区外沿沿半径走到 rr，再沿同心弧绕到目标角度，最后直线落到图例那行左端。
  // 出口取「扇区里离这行最近的角度」——行角落在扇区内就是一条纯径向线。
  function pieLeadPath(cx, cy, r, ang, rr, tx, ty){
    var a1 = Math.atan2(ty - cy, tx - cx);
    var d = a1 - ang;
    while(d > Math.PI) d -= Math.PI * 2;
    while(d < -Math.PI) d += Math.PI * 2;
    var x1 = cx + Math.cos(ang) * (r + 1), y1 = cy + Math.sin(ang) * (r + 1);
    var x2 = cx + Math.cos(ang) * rr, y2 = cy + Math.sin(ang) * rr;
    var x3 = cx + Math.cos(a1) * rr, y3 = cy + Math.sin(a1) * rr;
    return "M" + x1.toFixed(1) + " " + y1.toFixed(1) +
      "L" + x2.toFixed(1) + " " + y2.toFixed(1) +
      "A" + rr + " " + rr + " 0 0 " + (d > 0 ? 1 : 0) + " " + x3.toFixed(1) + " " + y3.toFixed(1) +
      "L" + tx.toFixed(1) + " " + ty.toFixed(1);
  }

  // 引线要等布局落定才知道每行在哪，所以画完饼再量一次，画进覆盖整块的 svg 里。
  function drawPieLeads(wrap){
    var svg = wrap.querySelector(".ppie-leads");
    var pie = wrap.querySelector(".ppie-svg[data-outer='1']");
    if(!svg || !pie) return;
    var wr = wrap.getBoundingClientRect();
    if(!wr.width) return;
    var pr = pie.getBoundingClientRect();
    var cx = pr.left - wr.left + pr.width / 2;
    var cy = pr.top - wr.top + pr.height / 2;
    // 用户 m19461 图6：放大档的饼半径不一样，引线半径从 svg 的 data-r 读，别写死 PIE_R。
    var rad = parseFloat(pie.getAttribute("data-r")) || PIE_R;
    var spans = String(pie.getAttribute("data-spans") || "").split(";");
    var rows = wrap.querySelectorAll(".pleg-right .pleg");
    var n = Math.min(rows.length, spans.length);
    if(n < 2){ svg.innerHTML = ""; return; }
    // 用户 m07156：每条线先按「贴着圈」的半径试，跟已经画过的弧撞上了才往外让一档；
    // 半径只增不减、行又从上到下排，所以线之间不会交叉。
    var used = [], d = "", kPrev = 0;
    for(var i = 0; i < n; i++){
      var sp = spans[i].split(",");
      var a0 = parseFloat(sp[0]), a1 = parseFloat(sp[1]);
      if(isNaN(a0) || isNaN(a1)) continue;
      var rr = rows[i].getBoundingClientRect();
      var tx = rr.left - wr.left - 3, ty = rr.top - wr.top + rr.height / 2;
      var t = Math.atan2(ty - cy, tx - cx);
      while(t < a0) t += Math.PI * 2;
      while(t > a0 + Math.PI * 2) t -= Math.PI * 2;
      var ang;
      if(t <= a1) ang = t;
      else ang = (t - a1 <= a0 + Math.PI * 2 - t) ? a1 : a0;
      // 别正好压在扇区边界上，往里让一点。
      var inset = Math.min(0.10, (a1 - a0) / 3);
      if(ang === a1) ang -= inset;
      else if(ang === a0) ang += inset;
      var lo = Math.min(ang, t), hi = Math.max(ang, t);
      var k = kPrev;
      while(k < 6){
        var list = used[k] || [], hit = false;
        for(var j = 0; j < list.length; j++){
          if(lo < list[j][1] - 0.02 && hi > list[j][0] + 0.02){ hit = true; break; }
        }
        if(!hit) break;
        k++;
      }
      if(k > 5) k = 5;
      (used[k] = used[k] || []).push([lo, hi]);
      kPrev = k;
      d += pieLeadPath(cx, cy, rad, ang, rad + 5 + k * 3, tx, ty);
    }
    svg.setAttribute("viewBox", "0 0 " + wr.width + " " + wr.height);
    svg.setAttribute("width", wr.width);
    svg.setAttribute("height", wr.height);
    svg.innerHTML = d ? "<path d='" + d + "' fill='none' stroke='currentColor' stroke-width='1' stroke-opacity='.5'/>" : "";
  }

  // 用户 m14524：右图例的百分比列原来钉死 46px，短百分比（2.8%）左边空出一大截，
  // 看着像两组数据之间留了很宽的空。改成按这张卡里最宽的百分比定列宽——
  // 值列右边缘仍然对齐（名字列 1fr 吸收余量），空隙只剩 column-gap。
  function fitPieLegendCols(){
    var el = document.getElementById("p-charts");
    if(!el) return;
    var legs = el.querySelectorAll(".plegend.pleg-right");
    for(var i = 0; i < legs.length; i++){
      var rows = legs[i].querySelectorAll(".pleg");
      if(!rows.length) continue;
      var max = 0;
      for(var j = 0; j < rows.length; j++){
        var p = rows[j].querySelector(".pleg-p");
        if(!p) continue;
        var rg = document.createRange();
        rg.selectNodeContents(p);
        var w = rg.getBoundingClientRect().width;
        if(w > max) max = w;
      }
      if(!max) continue;
      var pw = Math.ceil(max) + 1;
      for(var k = 0; k < rows.length; k++){
        rows[k].style.gridTemplateColumns = "8px minmax(0,1fr) auto " + pw + "px";
      }
    }
  }

  function drawPieLeadsAll(){
    fitPieLegendCols();
    // 用户 m20864 图5：弹出的饼图窗口里的引线也要画，不然放大后线全挤在圈上。
    var ws = document.querySelectorAll("#p-charts .ppie-wrap, #p-pie-modal .ppie-wrap");
    for(var i = 0; i < ws.length; i++) drawPieLeads(ws[i]);
  }

  // 用户 m06997：标题拆两行塞进左饼中间；有空格按空格拆，没有就前后各一半。
  function pieTitleLines(t){
    var s = String(t || "").trim();
    if(!s) return [];
    var sp = s.indexOf(" ");
    if(sp > 0) return [s.slice(0, sp), s.slice(sp + 1)];
    if(s.length <= 2) return [s];
    var half = Math.ceil(s.length / 2);
    return [s.slice(0, half), s.slice(half)];
  }

  // 饼心文字：一行时基线压在圆心下方，两行时上下各让半行。
  function pieCenterSvg(lines, cls1, cls2, box){
    var n = lines ? lines.length : 0;
    if(!n) return "";
    var B = box || PIE_BOX;
    var y0 = n > 1 ? (B / 2 - 2.5) : (B / 2 + 4);
    var out = "";
    for(var i = 0; i < n; i++){
      out += "<text x='" + (B / 2) + "' y='" + (y0 + i * 13).toFixed(1) + "' text-anchor='middle' class='" +
        (i ? (cls2 || cls1) : cls1) + "'>" + esc(lines[i]) + "</text>";
    }
    return out;
  }

  function pieSvgHtml(inner, outer, note, aria, anim, titleLines, totalLines, zoom, bare){
    // 用户 m19461 图6：放大档把饼框、外半径、内半径一起放大，引线半径跟着 data-r 走。
    var box = zoom ? PIE_ZOOM_BOX : PIE_BOX;
    var rad = zoom ? PIE_ZOOM_R : PIE_R;
    var irad = zoom ? PIE_ZOOM_IR : PIE_IR;
    var sumIn = 0, sumOut = 0;
    inner.forEach(function(p){ sumIn += p.value; });
    outer.forEach(function(p){ sumOut += p.value; });
    // 内圈从「最大那块正中朝上」开始画；外圈从「最大那块正中朝左」开始画——
    // 用户 m06997：小扇区全落在右边、紧挨模型图例，引线不用绕大半圈。
    var startIn = -Math.PI / 2 - (sumIn > 0 ? (inner[0].value / sumIn) * Math.PI : 0);
    var startOut = Math.PI - (sumOut > 0 ? (outer[0].value / sumOut) * Math.PI : 0);
    var ringIn = pieRingSlices(inner, sumIn, box / 2, box / 2, rad, irad, startIn, PIE_MODEL_COLORS);
    var ringOut = pieRingSlices(outer, sumOut, box / 2, box / 2, rad, irad, startOut, PIE_MODEL_COLORS);
    // 外圈每块的起止角，画引线用（引线出口取「扇区里离这行最近的角度」）。
    var spans = [], a = startOut;
    outer.forEach(function(p){
      var frac = sumOut > 0 ? p.value / sumOut : 0;
      spans.push(a.toFixed(4) + "," + (a + frac * Math.PI * 2).toFixed(4));
      a += frac * Math.PI * 2;
    });
    var leftLegend = inner.map(function(p, i){
      var pct = sumIn > 0 ? p.value / sumIn * 100 : 0;
      // 用户本轮第 ② 条：左图例不再只写「记忆 / 排序」这种功能短名——额外插件类写
      // 「插件名 + 功能名」（p.full，由 pricingPieItems 按 FN_LABELS 给），基础三类仍是短名。
      // 名字长了交给 CSS 省略号截断（.pleg-l .pleg-n），完整名字放 title，鼠标停上去能看全。
      var nm = String(p.full || p.name || "");
      var tip = String(p.title || nm);
      return "<div class='pleg pleg-l' title='" + esc(tip) + "'>" +
        "<span class='pleg-n'>" + esc(nm) + "</span>" +
        "<span class='pleg-p'>" + pct.toFixed(1) + "%</span>" +
        "<i style='background:" + (p.color || "#94a3b8") + "'></i></div>";
    }).join("");
    // 用户 m06710：模型那行要把百分比写回来；名字放不下由 CSS 省略。
    // 一列不能高过饼：行数超过六行就把行高压到饼高以内，引线按行心重算。
    var rowH = Math.min(PIE_ROW_H, Math.floor(box / Math.max(1, outer.length)));
    var rightLegend = outer.map(function(p, i){
      var pct = sumOut > 0 ? p.value / sumOut * 100 : 0;
      return "<div class='pleg' style='height:" + rowH + "px'>" +
        "<i style='background:" + (p.color || PIE_MODEL_COLORS[i % PIE_MODEL_COLORS.length]) + "'></i>" +
        "<span class='pleg-n' title='" + esc(p.name) + "'>" + esc(p.name) + "</span>" +
        "<span class='pleg-v'>" + esc(p.valueText) + "</span>" +
        "<span class='pleg-p'>" + pct.toFixed(1) + "%</span></div>";
    }).join("");
    var pieStyle = "width:" + box + "px;height:" + box + "px;";
    // 用户 m19461 图6：饼心那块（内圈）是放大/还原的点击区，透明圆盖在文字上面。
    var hitCircle = "<circle class='ppie-hit' cx='" + (box / 2) + "' cy='" + (box / 2) +
      "' r='" + irad + "' fill='transparent'/>";
    // 用户 m20864 图5：弹窗里只要两个饼和饼心文字，图例与引线由下面两张明细表接手（bare=true），
    // 免得图例、引线、明细表三套东西在同一个框里互相压字。
    return "<div class='ppie-wrap" + (bare ? " ppie-bare" : "") + "'>" +
      (bare ? "" : "<svg class='ppie-leads' aria-hidden='true'></svg>" +
        "<div class='plegend pleg-left'>" + leftLegend + "</div>") +
      "<svg class='ppie-svg' style='" + pieStyle + "' viewBox='0 0 " + box + " " + box + "' role='img' aria-label='" + esc(aria) + "'>" +
      ringIn + pieCenterSvg(titleLines, "ppie-t1", "ppie-t1", box) + hitCircle + "</svg>" +
      "<svg class='ppie-svg' data-outer='1' data-spans='" + spans.join(";") + "' data-r='" + rad + "' data-ir='" + irad +
        "' style='" + pieStyle + "' viewBox='0 0 " + box + " " + box + "' role='img' aria-label='" + esc(aria) + "'>" +
      ringOut + pieCenterSvg(totalLines, "ppie-t1", "ppie-t2", box) + hitCircle + "</svg>" +
      (bare ? "" : "<div class='plegend pleg-right'>" + rightLegend + "</div>") +
      "</div>" +
      (bare || !note ? "" : "<div class='pleg-note'>" + esc(note) + "</div>");
  }

  function pricingPieById(id){
    for(var i = 0; i < pricingPies.length; i++) if(pricingPies[i].id === id) return pricingPies[i];
    return null;
  }

  // 快捷区间：今天 / 昨天 / 本周 / 上周 / 本月 / 上月（按真实日历，周一开始）。
  function pricingQuickRange(kind){
    var today = pdToday();
    if(kind === "today") return { start: pdFmt(today), end: pdFmt(today) };
    if(kind === "yesterday"){ var y = pdAdd(today, -1); return { start: pdFmt(y), end: pdFmt(y) }; }
    // 用户 m29973：本周 / 上周 都按「最近 7 天」算，不再取自然周——
    // 周一当天点「本周」只剩一天，看着像没数据。
    if(kind === "thisweek") return { start: pdFmt(pdAdd(today, -6)), end: pdFmt(today) };
    if(kind === "lastweek") return { start: pdFmt(pdAdd(today, -13)), end: pdFmt(pdAdd(today, -7)) };
    if(kind === "lastmonth"){
      return { start: pdFmt(new Date(today.getFullYear(), today.getMonth() - 1, 1)),
               end: pdFmt(new Date(today.getFullYear(), today.getMonth(), 0)) };
    }
    return { start: pdFmt(new Date(today.getFullYear(), today.getMonth(), 1)), end: pdFmt(today) };
  }

  // 用户 m06116：三张饼都是双环——内圈按功能（决策 / JEV / 回复），外圈按模型。
  // 内圈三块固定，外圈最多 PIE_MAX_ROWS 块，多出来的并成一块灰的「其他 N 个」。
  var FN_SHORT = { decision: "决策", jev: "JEV", reply: "回复" };
  // 用户第 ⑦ 条：新加进来的类也要有饼图内圈的名字（左图例超过 4 字会截断，short 尽量给 2-4 字）。
  FN_EXTRA.forEach(function(x){ FN_SHORT[x.key] = x.short || x.label; });
  // 每张饼都能单选日期，不能让最后返回的区间替其他饼（或柱图）决定有哪些分类。
  // 只有旧版接口缺少清单时，才回退到已有分类；明确的 [] 表示这段时间没有额外类别。
  function pricingExtraKinds(list){
    if(!Array.isArray(list)) return null;
    var known = Object.create(null), seen = Object.create(null);
    FN_EXTRA.forEach(function(x){ known[x.key] = x; });
    var want = [];
    list.forEach(function(x){
      if(!x || !x.key){ return; }
      var key = String(x.key);
      if(seen[key] || FN_BASE_KEYS.indexOf(key) >= 0) return;
      seen[key] = true;
      var old = known[key];
      var agent = x.subagent ? (String(x.plugin_name || x.label || "").trim() || "未命名子代理") : "";
      want.push({
        key: key,
        label: agent || String(x.label || (old && old.label) || key),
        short: agent || String(x.short || (old && old.short) || x.label || key),
        color: String((old && old.color) || x.color || "#64748b"),
        plugin_name: agent || String(x.plugin_name || (old && old.plugin_name) || ""),
        subagent: !!x.subagent
      });
    });
    return want;
  }

  // 用户 m12780 第 ⑦ 条：后端 extra_kinds 才是权威清单——探针按真实调用过的插件和模型种类
  // 生成，插件没装或没调用过就不该多一根空柱子。就地改数组和对象，别整体重新赋值：
  // FN_KEYS / FN_COLORS / FN_LABELS / FN_SEG / FN_SHORT 都被上面的闭包按引用拿着。
  function fnSyncExtra(list){
    var want = pricingExtraKinds(list);
    if(!want) return false;
    var sig = function(arr){
      return arr.map(function(x){
        return x.key + "|" + x.label + "|" + x.short + "|" + x.color + "|" + (x.plugin_name || "") + "|" + (x.subagent ? 1 : 0);
      }).join(",");
    };
    if(sig(want) === sig(FN_EXTRA)){ return false; }
    FN_EXTRA.length = 0;
    want.forEach(function(x){ FN_EXTRA.push(x); });
    FN_KEYS.length = 0;
    FN_BASE_KEYS.forEach(function(k){ FN_KEYS.push(k); });
    want.forEach(function(x){ FN_KEYS.push(x.key); });
    // 后端不再报的类，插件名和分段色也跟着清掉，别让图例 title 挂着上一个插件的名字。
    Object.keys(FN_PLUGIN).forEach(function(k){
      if(FN_KEYS.indexOf(k) < 0){
        delete FN_PLUGIN[k];
        delete FN_SUBAGENT[k];
        if(FN_BASE_KEYS.indexOf(k) < 0) delete FN_SEG[k];
      }
    });
    want.forEach(function(x){
      FN_COLORS[x.key] = x.color;
      FN_LABELS[x.key] = x.label;
      FN_SHORT[x.key] = x.short;
      FN_PLUGIN[x.key] = x.plugin_name;
      FN_SUBAGENT[x.key] = !!x.subagent;
      FN_SEG[x.key] = fnSegFromColor(x.color);
    });
    return true;
  }

  function pieCapItems(list, fmt, zoom){
    // 用户 m19461 图6：放大以后右侧图例要「全部展开」，不再并成「其他 N 个」。
    if(zoom || list.length <= PIE_MAX_ROWS) return list;
    var keep = list.slice(0, PIE_MAX_ROWS - 1), rest = list.slice(PIE_MAX_ROWS - 1);
    var sum = 0;
    rest.forEach(function(p){ sum += p.value; });
    return keep.concat([{ name: "其他 " + rest.length + " 个", value: sum, valueText: fmt(sum), color: "#94a3b8" }]);
  }

  function pricingPieItems(pie, expand){
    var d = pie.data;
    if(!d) return null;
    var kinds = d.kinds || {}, parts = d.parts || [], total = d.total || {};
    var money = function(v){ return priceMoneyText(v) + (d.currency ? " " + d.currency : ""); };
    // 用户 m08100：右图例的数值要带单位（元 / 轮），跟饼心一致。
    // 左环：基础类和所选区间里的插件、子代理一类一块，按本图的指标统一计算占比。
    var fnItems = function(metric, fmt){
      var out = [];
      function add(k, extra){
        var v = Number((kinds[k] || {})[metric]) || 0;
        if(v <= 0) return;
        out.push({
          name: extra ? extra.short : FN_SHORT[k],
          full: extra ? extra.label : (FN_BASE_KEYS.indexOf(k) >= 0 ? FN_SHORT[k] : FN_LABELS[k]),
          title: fnFullName(k, extra),
          value: v,
          valueText: fmt(v),
          color: extra ? extra.color : FN_COLORS[k]
        });
      }
      var extras = pricingExtraKinds(d.extra_kinds);
      (extras ? FN_BASE_KEYS : FN_KEYS).forEach(function(k){ add(k); });
      if(extras) extras.forEach(function(x){ add(x.key, x); });
      out.sort(function(a, b){ return b.value - a.value; });
      return out;
    };
    // 外圈：按模型。老账本有些轮次没记下模型，按模型加起来会比总数少，
    // 补一块灰的「未记录模型」，中心数字才跟内圈对得上。
    var modelItems = function(metric, fmt, withRest){
      var out = [], sum = 0;
      parts.forEach(function(p){
        var v = Number(p[metric]) || 0;
        if(v > 0){ out.push({ name: String(p.model_name || p.model || ""), value: v, valueText: fmt(v) }); sum += v; }
      });
      if(withRest){
        var rest = (Number(total[withRest]) || 0) - sum;
        if(rest > 0) out.push({ name: "未记录模型", value: rest, valueText: fmt(rest), color: "#94a3b8" });
      }
      out.sort(function(a, b){ return b.value - a.value; });
      // 用户 m26146 图2：模型逐个配色，饼环和详情表用同一个 color；保留「未记录模型」的灰。
      // 用户 m26146 图2：模型逐个配色，饼环和详情表用同一个 color；保留「未记录模型」的灰。
      out.forEach(function(p, i){
        if(p.name === "未记录模型"){ p.color = "#94a3b8"; return; }
        if(!p.color) p.color = PIE_MODEL_COLORS[i % PIE_MODEL_COLORS.length];
      });
      return pieCapItems(out, fmt, !!(expand || (pie && pie.zoom)));
    };
    if(pie.id === "calls"){
      return { inner: fnItems("rounds", function(v){ return v + " 轮"; }),
               outer: modelItems("rounds", function(v){ return v + " 轮"; }, "rounds"),
               center: String(Number(total.rounds) || 0), centerSub: "轮", note: "",
               empty: "这段时间还没有调用。" };
    }
    if(pie.id === "tokens"){
      return { inner: fnItems("tokens", fmtBig),
               outer: modelItems("tokens", fmtBig, "tokens"),
               center: fmtBig(Number(total.tokens) || 0), centerSub: "token", note: "",
               empty: "这段时间还没有用量。" };
    }
    // 花费：一个价都没填的时候画不出花费占比，退回按 token 占比画，图不至于空着。
    var totalCost = Number(total.cost) || 0;
    var byCost = totalCost > 0;
    var unsetCount = parts.filter(function(p){
      var t = Number(p.tokens) || ((Number(p.input) || 0) + (Number(p.output) || 0));
      return (p.unset || p.has_unpriced) && t > 0;
    }).length;
    var note = "";
    var unpricedText = unsetCount + " 个模型有未定价用量";
    if(!byCost) note = (unsetCount ? unpricedText : "花费为 0") + "，先按 token 占比画。";
    else if(unsetCount) note = "另有 " + unpricedText + "，这部分不计费用。";
    return { inner: fnItems(byCost ? "cost" : "tokens", byCost ? money : fmtBig),
             outer: modelItems(byCost ? "cost" : "tokens", byCost ? money : fmtBig, ""),
             center: byCost ? priceMoneyText(totalCost) : fmtBig(Number(total.tokens) || 0),
             centerSub: byCost ? String(d.currency || "") : "token",
             note: note, empty: "这段时间还没有用量。" };
  }

  // 用户 m29947：饼图这边也改成「快捷 + 左右两个日历」，跟柱图一致。
  function pricingPiePopHtml(pie){
    var qs = [["today", "今天"], ["yesterday", "昨天"], ["thisweek", "本周"],
              ["lastweek", "上周"], ["month", "本月"], ["lastmonth", "上月"]];
    return "<div class='pdp'>" +
      "<div class='pdp-q'>" + qs.map(function(o){
        return "<button type='button' class='pdp-qb' data-pie='" + pie.id + "' data-q='" + o[0] + "'>" + o[1] + "</button>";
      }).join("") + "</div>" +
      pricingCalPairHtml() +
      "<div class='pdp-f'><span class='pdp-span'>" + esc(pricingCalSpanText()) + "</span>" +
      "<button type='button' class='pdp-ok' data-cal-apply='1'>应用</button></div>" +
      "</div>";
  }

  function pricingPieCardHtml(pie){
    var span = (pie.start && pie.end) ? pdSpanText(pie.start, pie.end) : "本月";
    var zoom = !!pie.zoom;
    var built = (pie.data && !pie.data.error) ? pricingPieItems(pie) : null;
    // 用户 m06997：标题挪进左饼中间（两行），总数挪进右饼中间，卡头只留右上角的区间按钮。
    var head = "<span class='prange pchart-range'><button type='button' class='prb pdp-btn" + (pie.open ? " on" : "") +
      "' data-pie='" + pie.id + "'>" + esc(span) + " ▾</button></span>";
    var body;
    if(!pie.data) body = "<div class='pchart-empty'>正在统计…</div>";
    else if(pie.data.error) body = "<div class='pchart-empty'>图表读取失败：" + esc(pie.data.error) + "</div>";
    else if(!built || (!built.inner.length && !built.outer.length)){
      body = "<div class='pchart-empty'>" + esc((built && built.empty) || "这段时间还没有数据。") + "</div>";
    }else{
      body = pieSvgHtml(built.inner, built.outer, built.note, pie.title, pie.anim,
        pieTitleLines(pie.title),
        [built.center, built.centerSub].filter(function(s){ return !!s; }), zoom);
    }
    return "<div class='pchart pchart-pie" + (zoom ? " zoomed" : "") + "' data-pie='" + esc(pie.id) + "'>" + head +
      "<div class='pchart-body" + (pie.anim ? " pchart-anim" : "") + "'>" + body + "</div>" +
      (pie.open ? pricingPiePopHtml(pie) : "") + "</div>";
  }

  // 用户 m04883：饼的数据是单独到的，只重画饼卡——柱图那张卡不跟着重建。
  // 用户 m05865：六张饼共用一次请求，回调会连着来六次；合并成一次重画。
  var pricingPiePaintQueued = 0;
  function paintPricingPies(){
    if(pricingPiePaintQueued) return;
    pricingPiePaintQueued = 1;
    Promise.resolve().then(function(){
      pricingPiePaintQueued = 0;
      paintPricingPiesNow();
    });
  }

  function paintPricingPiesNow(){
    var el = document.getElementById("p-charts");
    if(!el) return;
    var cards = el.querySelectorAll(".pchart-pie");
    if(cards.length !== pricingPies.length){ paintPricingTrend(); return; }
    for(var i = 0; i < pricingPies.length; i++){
      cards[i].outerHTML = pricingPieCardHtml(pricingPies[i]);
    }
    // 用户 m08100：弹层先同步摆好再画，别等下一帧——否则会先出现在卡片下面再跳上去，看着闪。
    settlePiePops();
    // 用户 m20864 图5：详情窗口开着的时候，区间一变就跟着重画。
    if(pricingPieModalId) paintPricingPieModal();
    // 引线要量完布局才画得准，等这一帧排完再补。
    requestAnimationFrame(drawPieLeadsAll);
  }

  // 用户 m07372：弹层默认往下开，饼卡在页面底部时会被视口切掉；放不下就翻到卡片上面。
  function settlePiePops(){
    var el = document.getElementById("p-charts");
    if(!el) return;
    var vh = window.innerHeight || document.documentElement.clientHeight || 0;
    var pops = el.querySelectorAll(".pchart-pie .pdp");
    for(var i = 0; i < pops.length; i++){
      var p = pops[i];
      p.classList.remove("pdp-up");
      var r = p.getBoundingClientRect();
      if(r.bottom > vh - 8 && r.top > r.height + 8) p.classList.add("pdp-up");
    }
  }

  // 用户 m08100：点按钮只开关弹层，不重画整张卡、也不重画柱图——以前整块重画会闪一下还卡。
  function paintPricingPiePopups(){
    var el = document.getElementById("p-charts");
    if(!el) return;
    var cards = el.querySelectorAll(".pchart-pie");
    for(var i = 0; i < pricingPies.length && i < cards.length; i++){
      var pie = pricingPies[i], card = cards[i];
      var btn = card.querySelector(".pdp-btn");
      if(btn){
        if(pie.open) btn.classList.add("on"); else btn.classList.remove("on");
      }
      var pop = card.querySelector(".pdp");
      if(pie.open && !pop) card.insertAdjacentHTML("beforeend", pricingPiePopHtml(pie));
      else if(!pie.open && pop) pop.parentNode.removeChild(pop);
    }
    settlePiePops();
  }

  // 用户 m20864 图5：点饼心改成弹一个居中的详情窗口——以前是把这张卡撑满一行，
  // 把下面的卡挤下去，看着像整页重排。窗口里饼放大一档，两侧按「功能 / 模型」列数值和占比。
  var pricingPieModalId = "";
  function pricingPieModalPie(){
    if(!pricingPieModalId) return null;
    if(!document.getElementById("p-charts")) return null;
    return pricingPieById(pricingPieModalId);
  }
  function pieModalRowsHtml(items, sum, title){
    if(!items || !items.length) return "";
    var rows = items.map(function(p){
      var pct = sum > 0 ? p.value / sum * 100 : 0;
      var nm = String(p.full || p.name || "");
      return "<div class='ppie-mrow'><i style='background:" + (p.color || "#94a3b8") + "'></i>" +
        "<span class='ppie-mn' title='" + esc(String(p.title || nm)) + "'>" + esc(nm) + "</span>" +
        "<span class='ppie-mv'>" + esc(String(p.valueText || "")) + "</span>" +
        "<span class='ppie-mp'>" + pct.toFixed(1) + "%</span></div>";
    }).join("");
    return "<div class='ppie-mlist'><div class='ppie-mlt'>" + esc(title) + "</div>" + rows + "</div>";
  }
  function pricingPieModalHtml(pie){
    // 用户 m26146 图2：展开后要看到全部模型，不能再并成「其他 N 个」。
    var built = (pie.data && !pie.data.error) ? pricingPieItems(pie, true) : null;
    var span = (pie.start && pie.end) ? pdSpanText(pie.start, pie.end) : "本月";
    var sumIn = 0, sumOut = 0;
    if(built){
      (built.inner || []).forEach(function(p){ sumIn += p.value; });
      (built.outer || []).forEach(function(p){ sumOut += p.value; });
    }
    var hasRows = !!(built && (((built.inner || []).length) || ((built.outer || []).length)));
    var body;
    if(!pie.data) body = "<div class='pchart-empty'>正在统计…</div>";
    else if(pie.data.error) body = "<div class='pchart-empty'>图表读取失败：" + esc(pie.data.error) + "</div>";
    else if(!built || (!built.inner.length && !built.outer.length)){
      body = "<div class='pchart-empty'>" + esc((built && built.empty) || "这段时间还没有数据。") + "</div>";
    }else{
      body = "<div class='ppie-mwrap'>" + pieSvgHtml(built.inner, built.outer, built.note, pie.title, false,
        pieTitleLines(pie.title), [built.center, built.centerSub].filter(function(s){ return !!s; }), true, true) + "</div>";
    }
    return "<div class='ppie-mask'>" +
      "<div class='ppie-modal' role='dialog' aria-modal='true' aria-label='" + esc(pie.title || "占比") + "'>" +
      "<div class='ppie-mhead'><span class='ppie-mtitle'>" + esc(pie.title || "") + "</span>" +
      "<span class='ppie-mspan'>" + esc(span) + "</span>" +
      "<button type='button' class='ppie-mx' title='关闭（Esc）'>×</button></div>" +
      "<div class='ppie-mbody" + (hasRows ? "" : " solo") + "'>" +
        (hasRows ? "<div class='ppie-mside ppie-mleft'>" + pieModalRowsHtml(built.inner, sumIn, "按功能") + "</div>" : "") +
        "<div class='ppie-mpie'>" + body + "</div>" +
        (hasRows ? "<div class='ppie-mside ppie-mright'>" + pieModalRowsHtml(built.outer, sumOut, "按模型") + "</div>" : "") +
      "</div></div></div></div>";
  }
  function pricingPieModalHost(){
    var host = document.getElementById("p-pie-modal");
    if(host) return host;
    host = document.createElement("div");
    host.id = "p-pie-modal";
    host.addEventListener("click", function(ev){
      var t = ev.target;
      if(!t || !t.closest) return;
      if((t.classList && t.classList.contains("ppie-mask")) || t.closest(".ppie-mx")) closePricingPieModal();
    });
    // 窗口开着的时候滚轮只滚窗口里的内容，别把后面的设置页带着滚。
    host.addEventListener("wheel", function(ev){
      var t = ev.target;
      if(t && t.closest && t.closest(".ppie-modal")) return;
      ev.preventDefault();
    }, { passive: false });
    document.body.appendChild(host);
    return host;
  }
  function paintPricingPieModal(){
    var host = document.getElementById("p-pie-modal");
    var pie = pricingPieModalPie();
    if(!pie){
      if(host) host.innerHTML = "";
      return;
    }
    host = pricingPieModalHost();
    host.innerHTML = pricingPieModalHtml(pie);
    requestAnimationFrame(drawPieLeadsAll);
  }
  function openPricingPieModal(id){
    if(!pricingPieById(id)) return;
    pricingPieModalId = id;
    paintPricingPieModal();
  }
  function closePricingPieModal(){
    if(!pricingPieModalId) return;
    pricingPieModalId = "";
    paintPricingPieModal();
  }
  document.addEventListener("keydown", function(ev){
    if(ev.key === "Escape" && pricingPieModalId) closePricingPieModal();
  });

  // 窗口宽度变了，饼和图例的位置跟着变，引线重画一次（防抖）。
  var pieLeadTimer = 0;
  window.addEventListener("resize", function(){
    if(pieLeadTimer) clearTimeout(pieLeadTimer);
    pieLeadTimer = setTimeout(function(){ pieLeadTimer = 0; drawPieLeadsAll(); }, 120);
  });

  // 用户 m05865：六张饼默认同一个区间，别为同一段数据发六次请求。
  var pricingPieInflight = {};

  function loadPricingPie(id, force){
    var pie = pricingPieById(id);
    if(!pie) return Promise.resolve();
    var r = (pie.start && pie.end) ? { start: pie.start, end: pie.end } : pricingQuickRange("month");
    var tag = r.start + ":" + r.end;
    if(!force && pie.data && pie.tag === tag && Date.now() - pie.at < 20000) return Promise.resolve();
    var seq = ++pie.seq;
    var job = pricingPieInflight[tag];
    if(!job){
      job = get(API + "/pricing/trend?range_key=window&start=" + r.start + "&end=" + r.end);
      pricingPieInflight[tag] = job;
      var done = function(){ if(pricingPieInflight[tag] === job) delete pricingPieInflight[tag]; };
      job.then(done, done);
    }
    return job.then(function(d){
      if(seq !== pie.seq) return;
      pie.data = (d && d.ok) ? d : { points: [], parts: [], total: {}, error: "接口没返回数据" };
      pie.tag = tag; pie.at = Date.now(); pie.anim = 1;
      paintPricingPies();
    }).catch(function(e){
      if(seq !== pie.seq) return;
      pie.data = { points: [], parts: [], total: {}, error: String((e && e.message) || e) };
      pie.tag = tag; pie.at = Date.now(); pie.anim = 1;
      paintPricingPies();
    });
  }

  function loadPricingPies(force){
    pricingPies.forEach(function(p){ loadPricingPie(p.id, force); });
  }

  // 图表统计所选日期内所有账期，不跟随单价表切换。
  function setPricingTrend(data){
    pricingTrend = data;
    fnSyncExtra(data && data.extra_kinds);
  }

  // 用户本轮第 4 条：设置页改了插件命名以后，价目页的图和图例要按新名字重画——
  // 把 20 秒的请求缓存清掉（pricingTrendAt / pie.at），下次进价目页重新拉一次，
  // extra_kinds 里的 label 才会跟着变。
  function pricingForgetNames(){
    pricingTrendAt = 0;
    pricingTrendRangeLoaded = "";
    pricingPies.forEach(function(p){ p.at = 0; p.data = null; p.tag = ""; });
  }

  // 用户 m19975：图表按日历切，跟上面表格的区间不是一回事，标题里写清画的是哪一段。
  function pricingTrendSpanText(){
    var pts = (pricingTrend && pricingTrend.points) || [];
    if(!pts.length) return "";
    var a = pricingDrawnStartLabel || pts[0].label || "", b = pts[pts.length - 1].label || "";
    var txt = a === b ? a : (a + " ~ " + b);
    // 用户 m21274：按周那一档的横轴是每周的周一，顺手把「几周」写出来。
    if(pricingTrend && pricingTrend.range === "week") txt += "（" + pts.length + " 周）";
    return txt;
  }

  // 用户 m04883：柱图那张卡单独拆出来——翻窗口时只换它，三张饼不跟着重建。
  function pricingBarCardInner(width){
    // 用户 m29947：区间那行日期也按记分牌翻——只滚变了的字。
    // 用户 m15463：先画图再写标题——图里切片之后才知道真正画的是哪几天。
    var chartHtml = pricingBarChartHtml(width);
    var spanHtml = htmlRollText("trendSpan", pricingTrendSpanText());
    // 用户 m09408：弹层要跟着按钮走，所以放进按钮所在的 span 里——span 是 position:relative，弹层以它为定位祖先。
    // 用户第 ⑦ 条：区间按钮右边加「简化模式」开关——简化时所有柱子合成一根。
    var curMode = barMode();
    var simpleBtn = "<span class='pbar-modes' role='group' aria-label='柱图模式'>" +
      "<button type='button' data-barmode='minimal' class='" + (curMode === "minimal" ? "on" : "") + "' title='每天合成一根总柱，点击柱子查看分项'>极简模式</button>" +
      "<button type='button' data-barmode='simple' class='" + (curMode === "simple" ? "on" : "") + "' title='保留决策 / 回复（含子代理）/ 插件三根柱，点击柱子查看分项'>简化模式</button>" +
      "<button type='button' data-barmode='detail' class='" + (curMode === "detail" ? "on" : "") + "' title='按每个功能、子代理和插件分别画柱'>分项模式</button>" +
      "</span>";
    var autoBadge = pricingBarAutoSimple
      ? "<span class='pchart-auto' title='这段天数太多，已自动降档避免拥挤'>已自动简化</span>" : "";
    return "<div class='pchart-h'><b>用量与花费</b><span class='pchart-sub'>" + spanHtml + autoBadge + "</span>" +
      "<span class='prange pchart-range' id='p-trend-range'>" + pricingTrendRangeHtml() +
      (pricingCal.open ? pricingTrendPopHtml() : "") + "</span>" + simpleBtn + "</div>" +
      "<div class='pchart-body'>" + chartHtml + "</div>";
  }

  function pricingBarCardHtml(width){
    // 用户 m22781：那行「柱 = … 折线 = …」的说明删掉，只留区间。
    return "<div class='pchart'>" + pricingBarCardInner(width) + "</div>";
  }

  function pricingChartsInner(width){
    return pricingBarCardHtml(width) + pricingPies.map(pricingPieCardHtml).join("");
  }

  var pricingChartRO = null, pricingChartROEl = null, pricingChartW = 0, pricingChartROTimer = 0;

  // 图按左卡的实际宽度画：以前拿的是整行宽度，viewBox 被缩到 0.57 倍，字小得看不清。
  // 用户 m04883：观察器只建一次——以前每次重画都 disconnect 再新建，快速滚动时白搭开销。
  function watchPricingCharts(){
    var el = document.getElementById("p-charts");
    if(!el || typeof ResizeObserver === "undefined") return;
    if(pricingChartRO && pricingChartROEl === el) return;
    if(pricingChartRO) pricingChartRO.disconnect();
    pricingChartROEl = el;
    pricingChartRO = new ResizeObserver(function(){
      var card = el.querySelector(".pchart");
      var w = card ? Math.round(card.clientWidth) : 0;
      // 只认宽度变化：高度是内容撑出来的，跟着变会自己触发自己。
      // 用户 m07837：差几十像素（滚动条、图例换行）不算变——以前每 0.5 秒整块重画一次，
      // 饼卡的弹层刚打开就被冲掉，看着像「按钮打不开」。真缩放窗口才重画，且防抖一次。
      if(!w || Math.abs(w - pricingChartW) < 40) return;
      if(pricingChartROTimer) clearTimeout(pricingChartROTimer);
      pricingChartROTimer = setTimeout(function(){
        pricingChartROTimer = 0;
        var c2 = el.querySelector(".pchart");
        var w2 = c2 ? Math.round(c2.clientWidth) : 0;
        if(!w2 || Math.abs(w2 - pricingChartW) < 40) return;
        pricingChartW = w2;
        el.innerHTML = pricingChartsInner(w2);
        pricingPies.forEach(function(p){ p.anim = 0; });
        // 整块重画会把饼卡的引线和弹层翻上状态一起冲掉，补一次（弹层同步摆好，别等下一帧）。
        settlePiePops();
        requestAnimationFrame(drawPieLeadsAll);
      }, 260);
    });
    pricingChartRO.observe(el);
  }

  // 用户 m20864 图5：换量程时让曲线（和它的价格标签）从旧高度缓缓升降到新高度，
  // 而不是「啪」一下整条换位置。只动 .plinewrap，柱子和坐标轴是新的高度、静态不动。
  // 用户 m32065：整段滚动共用的「幽灵范围」——上一屏画过的日期区间（含它自己垫在裁切框外的 pad 天）。
  // 连滚时每一段都从这段区间里切 pad 天，前一段垫在左边的那几天不会整组消失。
  var pricingGhostFrom = "", pricingGhostTo = "";
  // 用户 m32065：这一帧翻页动画的结束时刻（毫秒时间戳），给后台刷新重画让路；0 表示没有动画在走。
  var pricingPanUntil = 0;

  /* PAN_PURE_BEGIN — tests/_v32065_pricing_pan_check.py 直接切出这一段，在 node 里跑真函数断言。 */
  // 曲线两头的外延：按这一帧真实要走的位移算，左右各算各的。
  // panPx 是这一帧动画的起始位移（正=内容先偏右再滑回 0），panHasDelta 是有没有量到共同日期的真实位移，
  // slot 是一天平均槽宽（量不到位移时按一格外延）。
  function pricingPanLineExtra(panPx, panHasDelta, slot){
    var lead = panHasDelta ? 0 : Math.max(0, Number(slot) || 0);
    var px = Number(panPx) || 0;
    return { left: (px > 0 ? px : 0) + lead, right: (px < 0 ? -px : 0) + lead };
  }

  // 用户 m32065：后台刷新要等多久才能重画——动画还没走完就返回剩余毫秒（至少 60，留一帧余量），
  // 走完了返回 0（可以立刻画）。实测不等待会把 162px 的翻页动画中途摘掉。
  function pricingPanWaitLeft(now, until){
    var left = Number(until) - Number(now);
    if(!(left > 0)) return 0;
    return Math.max(60, left + 40);
  }

  // 翻窗口时垫在裁切框外的那几天：从「幽灵范围」里切，切不到再退回上一帧的点。
  // winPts 这一帧可见的点 / prevPts 上一帧可见的点 / ghost{from,to,dir} 上一屏画过的区间（dir 是这一帧翻页方向） /
  // sliceAt(from,to) 按日期取点（生产环境是本月缓存切片）/ active 是不是翻页这一帧 / maxDays 两边最多各留几天 /
  // skipHead 柱图拟合丢掉的头部天数：窗口首日不一定就是真正画出来的首日（m30814）。
  function pricingPadPlan(winPts, prevPts, ghost, sliceAt, active, maxDays, skipHead){
    var keyOf = function(p){ return String((p && (p.key || p.label)) || ""); };
    var out = { active: !!active, prev: [], next: [], ghostFrom: "", ghostTo: "" };
    var win = winPts || [];
    // m30814：先去掉拟合丢掉的头部天数，firstNew 才是真正画出来的第一天，左垫那几天才切得出来。
    var skip = Number(skipHead) > 0 ? Math.min(Math.round(Number(skipHead)), Math.max(0, win.length - 1)) : 0;
    if(skip > 0) win = win.slice(skip);
    if(!out.active || !win.length) return out;
    var toDay = function(s){ return Date.parse(String(s) + "T00:00:00Z"); };
    var addDay = function(s, n){ return new Date(toDay(s) + n * 86400000).toISOString().slice(0, 10); };
    var diffDay = function(a, b){ return Math.round((toDay(b) - toDay(a)) / 86400000); };
    var firstNew = keyOf(win[0]), lastNew = keyOf(win[win.length - 1]);
    if(isNaN(toDay(firstNew)) || isNaN(toDay(lastNew))) return out;
    var prev = prevPts || [];
    var lim = Math.max(0, Number(maxDays) || 0);
    var gFrom = (ghost && ghost.from) || "", gTo = (ghost && ghost.to) || "";
    // 幽灵范围还没建立时，从上一帧的可见窗口起（第一格）
    if(!gFrom && prev.length) gFrom = keyOf(prev[0]);
    if(!gTo && prev.length) gTo = keyOf(prev[prev.length - 1]);
    if(!gFrom || isNaN(toDay(gFrom))) gFrom = firstNew;
    if(!gTo || isNaN(toDay(gTo))) gTo = lastNew;
    // 别越滚越多：两边各留 lim 天
    if(diffDay(gFrom, firstNew) > lim) gFrom = addDay(firstNew, -lim);
    if(diffDay(lastNew, gTo) > lim) gTo = addDay(lastNew, lim);
    if(gFrom > firstNew) gFrom = firstNew;
    if(gTo < lastNew) gTo = lastNew;
    var pick = function(from, to){
      if(typeof sliceAt === "function"){
        var sl = sliceAt(from, to);
        if(sl && sl.length) return sl;
      }
      var pts = [];
      prev.forEach(function(p){ var k = keyOf(p); if(k && k >= from && k <= to) pts.push(p); });
      return pts;
    };
    if(gFrom < firstNew){
      var pe = addDay(firstNew, -1);
      if(pe >= gFrom) out.prev = pick(gFrom, pe);
    }
    if(gTo > lastNew){
      var ns = addDay(lastNew, 1);
      if(ns <= gTo) out.next = pick(ns, gTo);
    }
    // 用户 m32065：一次翻页里两侧的 pad 天不会同时露出来——整组 pad 只有一个 --pdx，
    // 混在一起时左边刚离开的那几天会被按右边的正号往右推，动画走完还停在框里，看着就是残影。
    // 只留「离开窗口的那一侧」；不传方向时两边都留（离线测试与首帧仍按老行为）。
    var gDir = Number((ghost && ghost.dir) || 0) || 0;
    if(gDir > 0) out.next = [];
    else if(gDir < 0) out.prev = [];
    out.ghostFrom = gFrom;
    out.ghostTo = gTo;
    return out;
  }

  // 用户 m18000 / m30814：pad 天滑完要停在哪——垫在右边就整组推到右裁切框外，垫在左边就推到左裁切框外。
  // 抽成纯函数是为了能离线断言真实取值（tests/_m30814_chart_leftpad.py 直接切这一段来跑）。
  function pricingPadExit(contentLeft, contentW, gapW, W, padL, padR, hasNext, hasPrev){
    if(hasNext) return Math.max(0, (W - padR) - (contentLeft + contentW + gapW));
    if(hasPrev) return -Math.max(0, (contentLeft - gapW) - padL);
    return 0;
  }
  // 用户 m32065：这一帧曲线要补多少纵向位移——按共同日期的纵坐标差取平均，再叠上上一段没走完的那截。
  // 单独拎出来是为了离线跑真函数断言（animatePricingSettle 只管套到 DOM 上）。
  function pricingSettleShift(before, now, carried){
    var dy = 0;
    if(before && now && before.ys && now.ys && before.labels){
      var old = {};
      for(var i = 0; i < before.labels.length; i++){ if(before.labels[i]) old[before.labels[i]] = before.ys[i]; }
      var sum = 0, cnt = 0;
      for(var j = 0; j < now.labels.length; j++){
        var a = old[now.labels[j]], b = now.ys[j];
        if(a === undefined || !isFinite(a) || !isFinite(b)) continue;
        sum += (a - b); cnt++;
      }
      if(cnt >= 3) dy = sum / cnt;
    }
    // 上一段还没走完就重画时节点会被换掉、动画从 0 重来，曲线会先跳回旧高度；叠上这一截是接着走。
    dy += Number(carried) || 0;
    // 高价那天滑进/滑出窗口时量程整段换（8 天窗口实测最大跳 174px），原来的 ±14px 上限只补了个零头、
    // 剩下 160px 一帧瞬移。上限放到约 0.7 个绘图高度（plotH 368）。
    if(dy > 260) dy = 260;
    else if(dy < -260) dy = -260;
    return dy;
  }
  /* PAN_PURE_END */

  function animatePricingSettle(before, carried){
    var g = document.querySelector("#p-charts .pchart:not(.pchart-pie) .plinewrap");
    if(!g) return;
    var dy = pricingSettleShift(before, pricingLineYPrev, carried);
    // 量程没变（相邻两天差不多高）就不动，顺手把上一次留下的类清掉，免得一直挂着。
    if(Math.abs(dy) < 1.5){ g.classList.remove("settle"); return; }
    g.style.setProperty("--pdy", dy.toFixed(1) + "px");
    // 用户 m32065：距离越远走得越久（200~460ms），174px 的整段换量程也不会一帧瞬移完。
    g.style.setProperty("--psdur", Math.round(Math.max(200, Math.min(460, Math.abs(dy) * 2.4))) + "ms");
    g.classList.remove("settle");
    void g.getBoundingClientRect();
    g.classList.add("settle");
  }
  function paintPricingTrend(){
    var el = document.getElementById("p-charts");
    if(!el) return;
    // 用户 m18000：重画前先记下上一帧此刻滑到哪儿，新的一帧从那个位置接着走。
    var prevPlot = el.querySelector(".pchart-svg .pplot");
    var prevTx = 0;
    if(prevPlot){
      var mt = /matrix\(([^)]+)\)/.exec(String(getComputedStyle(prevPlot).transform || ""));
      if(mt){
        var nums = mt[1].split(",");
        prevTx = parseFloat(nums[4]) || 0;
      }
    }
    // 先铺一次骨架量出左卡真实宽度，再按这个宽度重画（柱图在 2.4fr 的左卡里，不是整行宽）。
    // 用户 m04883：宽度量过一次就记住，之后只换柱图那张卡——以前每次翻窗口都要整块重画两遍，
    // 快速滚动时就是「卡一下」。
    var w = pricingChartW;
    if(!w){
      // 先铺一次骨架量宽度，量完把翻字基准还原，免得第二次画的时候「已经一样了」不翻。
      var rollSnap = JSON.parse(JSON.stringify(_rollPrev));
      el.innerHTML = pricingChartsInner(0);
      var card = el.querySelector(".pchart");
      w = card ? Math.round(card.clientWidth) : 0;
      pricingChartW = w;
      _rollPrev = rollSnap;
    }
    pricingPanFrom = prevTx;
    // 用户 m18000：把上一帧有、这一帧没有的那几天挑出来，垫在可见窗口左右两侧的裁切框外。
    // 整块只有一层，滑动时不会出现两份内容，也就没有重影。
    // 用户 m32065：连滚时只留「上一帧掉出去的那几天」不够——每一段重画都会把上一次垫的 pad 组整组换掉，
    // 前一段还在靠它撑着左半边，新一帧里那几天已经没了，柱子就提前消失、滑过去又冒出来，看着像残影。
    // 现在整段滚动共用一个「幽灵范围」，只把新窗口以外的部分切出来。
    // 用户 m30814：柱图内部还会再拟合一次（可滚窗口按整根柱铺，只画最后几天），
    // 所以这里的「窗口第一天」往往比「真正画出来的第一天」早好几天。旧写法把整个窗口点丢进来，
    // 新窗口第一天就等于 firstNew，左垫那几天永远切不出来——快滚看更晚日期时左边缘就露一条空白带。
    // 把拟合丢掉的头部天数当 skipHead 传进去，padPlan 从真正画出来的第一天往前切。
    var padWinPts = (pricingTrend && pricingTrend.points) || [];
    var padFit = 0;
    if(padWinPts.length > 1 && pricingWinScrollable()){
      var padPlotW = Math.max(520, Math.round(w || 900)) - PRICING_PAD_L - PRICING_PAD_R;
      padFit = pricingBarFitFrom(pricingLiveCounts(padWinPts, barSeries()), padPlotW);
    }
    var padPlan = pricingPadPlan((pricingTrend && pricingTrend.points) || [], pricingPrevPoints,
      { from: pricingGhostFrom, to: pricingGhostTo, dir: pricingAnimDir },
      function(f, t){ var sl = pricingTrendSlice(f, t); return (sl && sl.points) || []; },
      pricingAnimDir, 12, padFit);
    if(padPlan.active){
      pricingPadPrev = padPlan.prev;
      pricingPadNext = padPlan.next;
      pricingGhostFrom = padPlan.ghostFrom;
      pricingGhostTo = padPlan.ghostTo;
    }else{
      pricingPadPrev = [];
      pricingPadNext = [];
      pricingGhostFrom = "";
      pricingGhostTo = "";
    }
    pricingPrevPoints = null;
    var beforeLine = pricingLineYPrev;
    // 用户 m32065：上一段 settle 还在走的话，把此刻已经走到的纵向位移记下来，新一段从这儿接上。
    var lineCarried = 0;
    var prevWrap = el.querySelector(".pchart:not(.pchart-pie) .plinewrap");
    if(prevWrap){
      var wm = /matrix\(([^)]+)\)/.exec(String(getComputedStyle(prevWrap).transform || ""));
      if(wm){
        var wn = wm[1].split(",");
        lineCarried = parseFloat(wn[5]) || 0;
      }
    }
    var barCard = el.querySelector(".pchart:not(.pchart-pie)");
    if(barCard){
      barCard.innerHTML = pricingBarCardInner(w);
      // 用户 m20864 图5：这一帧如果换了纵轴量程（高峰那天滑出/滑进窗口），曲线和它的价格
      // 标签就从上一帧的位置慢慢升降到新位置，不再「啪」一下整条挪位。
      animatePricingSettle(beforeLine, lineCarried);
    }else{
      el.innerHTML = pricingChartsInner(w);
      pricingPies.forEach(function(p){ p.anim = 0; });
    }
    pricingAnimDir = 0;
    pricingPanDays = 0;
    pricingPanFrom = 0;
    pricingPies.forEach(function(p){ p.anim = 0; });
    watchPricingCharts();
  }

  // 用户 m26146 图4：默认窗口的每日数据一次取到「本月 1 号 → 今天」，翻窗口时按日期切片，
  // 不再每批都发请求；动画重叠由 app.js 的 PRICING_PAN_OVERLAP_MS 控制。
  function pricingTrendPadRange(){
    var r = pricingWinRange();
    var padStart = r.start.slice(0, 7) + "-01";
    var padEnd = r.end;
    var today = pdFmt(pdToday());
    if(padEnd > today) padEnd = today;
    if(padStart > padEnd) padStart = padEnd;
    return { start: padStart, end: padEnd };
  }

  function pricingTrendSlice(start, end){
    var c = pricingTrendPad;
    if(!c) return null;

    var pts = [];
    (c.points || []).forEach(function(p){
      var k = String((p && (p.key || p.label)) || "");
      if(k >= start && k <= end) pts.push(p);
    });
    var total = { tokens: 0, rounds: 0, cost: 0, priced: true };
    pts.forEach(function(p){
      total.tokens += Number(p.tokens) || 0;
      total.rounds += Number(p.rounds) || 0;
      total.cost += Number(p.cost) || 0;
      if(p.priced === false) total.priced = false;
    });
    return {
      ok: true, range: c.range || "day", start_day: start, end_day: end,
      points: pts, parts: [], total: total, kinds: c.kinds || {},
      extra_kinds: c.extra_kinds || [], unit: c.unit, currency: c.currency,
      timezone: c.timezone, prev: c.prev, next: c.next
    };
  }

  function pricingTrendApplyWindow(start, end){
    var d = pricingTrendSlice(start, end);
    if(!d) return false;
    // 用户 m18000：翻页前把上一帧的数据点留一份，重画时用来挑出离开窗口的那几天。
    pricingPrevPoints = (pricingTrend && pricingTrend.points) || null;
    setPricingTrend(d);
    pricingTrendAt = Date.now();
    pricingTrendRangeLoaded = "window:" + start + ":" + end;
    paintPricingTrend();
    return true;
  }

  // 用户 m32065：后台刷新回来的那一帧要避开正在走的翻页动画——
  // 重画会把 .pplot 的 .pan 换掉（transform 直接归零），动画半路被摘掉看着就是顿一下。
  // 还在动就等这一段走完再补，返回 "painted"/"deferred"/"failed"。
  var pricingTrendIdleTimer = 0;
  function pricingTrendApplyWhenIdle(){
    var cur = pricingWinRange();
    var until = pricingPanUntil || 0;
    // pricingAnimDir 在画完就归零了，所以还要看记下来的动画结束时刻；两者取晚的那个。
    if(pricingAnimDir && (pricingPanDurMs || 0) > 0){
      var byDir = Date.now() + (pricingPanDurMs || 0);
      if(byDir > until) until = byDir;
    }
    var wait = pricingPanWaitLeft(Date.now(), until);
    if(wait){
      clearTimeout(pricingTrendIdleTimer);
      pricingTrendIdleTimer = setTimeout(function(){
        pricingTrendIdleTimer = 0;
        pricingTrendApplyWhenIdle();
      }, wait);
      return "deferred";
    }
    return pricingTrendApplyWindow(cur.start, cur.end) ? "painted" : "failed";
  }

  // 取「本月 1 号 → 今天」这段缓存。连滚时每次调用都只是去刷新，画图不等它。
  function pricingTrendRefreshPad(padR){
    var padTag = padR.start + ":" + padR.end;
    if(pricingTrendPadLoading && pricingTrendPadLoading.tag === padTag){
      return pricingTrendPadLoading.p;
    }
    var seq = ++pricingTrendSeq;
    var task = get(API + "/pricing/trend?range_key=window&start=" + padR.start + "&end=" + padR.end).then(function(d){
      if(seq !== pricingTrendSeq) return;
      if(d && d.ok){
        pricingTrendPad = {
          start: padR.start, end: padR.end, points: d.points || [],
          range: d.range, kinds: d.kinds, extra_kinds: d.extra_kinds,
          unit: d.unit, currency: d.currency, timezone: d.timezone,
          prev: d.prev, next: d.next, history: d.history, at: Date.now()
        };
      }
      if(pricingTrendApplyWhenIdle() !== "failed") return;
      var cur = pricingWinRange();
      pricingPrevPoints = (pricingTrend && pricingTrend.points) || null;
      setPricingTrend((d && d.ok) ? d : { points: [], parts: [], total: {}, error: "接口没返回数据" });
      pricingTrendAt = Date.now();
      pricingTrendRangeLoaded = "window:" + cur.start + ":" + cur.end;
      paintPricingTrend();
    }).catch(function(e){
      if(seq !== pricingTrendSeq) return;
      if(pricingTrendApplyWhenIdle() !== "failed") return;
      var cur = pricingWinRange();
      setPricingTrend({ points: [], parts: [], total: {}, error: String((e && e.message) || e) });
      pricingTrendAt = Date.now();
      pricingTrendRangeLoaded = "window:" + cur.start + ":" + cur.end;
      paintPricingTrend();
    });
    pricingTrendPadLoading = { tag: padTag, p: task };
    task.then(function(){
      if(pricingTrendPadLoading && pricingTrendPadLoading.p === task) pricingTrendPadLoading = null;
    }, function(){
      if(pricingTrendPadLoading && pricingTrendPadLoading.p === task) pricingTrendPadLoading = null;
    });
    return task;
  }

  function loadPricingTrend(mode, force){
    var m = (mode === "default" || mode === "thisweek" || mode === "lastweek" ||
             mode === "month" || mode === "lastmonth" || mode === "custom") ? mode : "default";
    pricingTrendMode = m;
    if(m !== "month" && m !== "lastmonth"){
      var r = pricingWinRange();
      var padR = pricingTrendPadRange();
      var padFresh = pricingTrendPad && Date.now() - pricingTrendPad.at < 60000;
      var padCovers = pricingTrendPad && pricingTrendPad.start <= r.start && pricingTrendPad.end >= r.end;
      // 用户 m32065：缓存过期（60 秒）但范围还盖得住窗口时，先用旧切片把这一帧画出来，再去后台刷新。
      // 以前这一步直接走网络，paint 要等一个来回（实测冷缓存首段卡 218ms，整段滚动停在那儿），
      // 滚轮又是在 loadPricingTrend().then 里才放行 pricingPanBusy，于是一卡一大片。
      if(!force && padCovers){
        var painted = pricingTrendApplyWindow(r.start, r.end);
        if(!padFresh && !pricingTrendPadLoading) pricingTrendRefreshPad(padR);
        if(painted) return Promise.resolve();
      }
      return pricingTrendRefreshPad(padR);
    }
    var url = "/pricing/trend?range_key=" + m;
    clearTimeout(pricingTrendIdleTimer);
    pricingTrendPadLoading = null;
    var tag = m;
    if(!force && pricingTrend && pricingTrendRangeLoaded === tag && Date.now() - pricingTrendAt < 20000){
      paintPricingTrend();
      return Promise.resolve();
    }
    var seq2 = ++pricingTrendSeq;
    return get(API + url).then(function(d){
      if(seq2 !== pricingTrendSeq) return;
      // 用户 m18000：翻页前把上一帧的数据点留一份，重画时用来挑出离开窗口的那几天。
      pricingPrevPoints = (pricingTrend && pricingTrend.points) || null;
      setPricingTrend((d && d.ok) ? d : { points: [], parts: [], total: {}, error: "接口没返回数据" });
      pricingTrendAt = Date.now();
      pricingTrendRangeLoaded = tag;
      paintPricingTrend();
    }).catch(function(e){
      if(seq2 !== pricingTrendSeq) return;
      setPricingTrend({ points: [], parts: [], total: {}, error: String((e && e.message) || e) });
      pricingTrendAt = Date.now();
      pricingTrendRangeLoaded = tag;
      paintPricingTrend();
    });
  }

  var pdelTimer = 0;
  function armPricingDelete(btn){
    if(!btn) return;
    btn.setAttribute("data-armed", "1");
    btn.textContent = "确认";
    if(pdelTimer) clearTimeout(pdelTimer);
    pdelTimer = setTimeout(function(){ pdelTimer = 0; disarmPricingDelete(null); }, 3000);
  }
  function disarmPricingDelete(btn){
    var t = btn || document.querySelector("#pricing-box [data-armed='1']");
    if(!t) return;
    t.removeAttribute("data-armed");
    t.textContent = "删除";
  }

  // 绑定用 onclick/oninput 直接赋值（不是 addEventListener）：重绘多次也只会挂一次，不会叠。
  function collectPricing(){
    var models = {};
    Array.prototype.forEach.call(document.querySelectorAll("#pricing-box tr[data-pmodel]"), function(tr){
      var name = tr.getAttribute("data-pmodel");
      var value = function(field){
        var el = tr.querySelector("[data-pfield='" + field + "']");
        return el && el.type === "checkbox" ? !!el.checked : String(el && el.value || "").trim();
      };
      var a=value("in"), b=value("out"), c=value("cache"), prov=value("provider");
      // 用户 m14209：按次计价由「高峰价左边」的开关控制；开关关着就不按次算
      // （关掉时前端已经把单价框清空，这里再兜一层，避免旧 DOM 残留值被当成按次计费）。
      var pc = value("per_call_on") ? value("per_call") : "";
      var p=pricingPeak();
      ["in","out","cache"].forEach(function(k){ var v=value("peak."+k); p[k]=v === "" ? null : Number(v); });
      p.enabled=value("peak.enabled"); p.weekends=!value("peak.weekends");
      p.periods=pricingPeriodsFromRow(tr);
      p.start=p.periods.length ? p.periods[0].start : ""; p.end=p.periods.length ? p.periods[0].end : "";
      // Keep legacy all-unset ordinary rows out of the persisted table. A peak
      // schedule/override itself is meaningful, including an explicit free 0.
      // 用户 m23442：weekends 的默认值翻过来了（true = 周末按高峰算），所以「没改过」的判据也跟着翻。
    if(a === "" && b === "" && c === "" && pc === "" && !prov && !p.enabled && p.weekends && !p.periods.length && p.in === null && p.out === null && p.cache === null) return;
      models[name]={in:a === "" ? 0 : Number(a), out:b === "" ? 0 : Number(b), cache:c === "" ? 0 : Number(c), per_call:pc === "" ? 0 : Number(pc), provider:prov, peak:p};
    });
    return models;
  }

  function validatePricing(models){
    var names=Object.keys(models);
    for(var i=0;i<names.length;i++){
      var m=models[names[i]], p=m.peak;
      var prices=[m.in,m.out,m.cache,m.per_call,p.in,p.out,p.cache];
      for(var j=0;j<prices.length;j++){
        if(prices[j] !== null && (!isFinite(prices[j]) || prices[j] < 0)) return "单价必须是非负数；高峰价可留空继承";
      }
    }
    return "";
  }

  var ADAPTIVE_ROWS = [
    { k: "adaptive_step", unit: "%" },
    // v3.84（用户 m04084 第 3 条）：调参间隔——以前是写死的 10 分钟、而且只在「触发并结算」
    // 时才调，概率低的时段可能一小时都调不上一次；现在判定时也调，间隔由这一项管。
    { k: "adaptive_tune_minutes", unit: "分钟", sub: "越小跟得越快" },
    // v3.81（用户 m02645 图2）：「节奏松紧」搬到「节奏模式」那一组了——节奏器现在是概率 /
    // 曲线 / 动态调整三种模式共用，不再只属于动态调整。
    { k: "stats_window_days", unit: "天" }
  ];
  // v3.72（用户第 8 / 9 条）：这两项的上下限 schema 里没写、/config 的 bounds 也不一定有，
  // 页面自己兜一层：数据使用最少 7 天，回看周数 4-12 周（renderAdaptiveRow 里做夹值）。
  // A3（用户 m26791）：上限 52 → 12，跟后端 _BOUNDS 和「分桶最多扫 120 天」对齐。
  var ADAPTIVE_LIM = {
    adaptive_tune_minutes: [1, 120],
    stats_window_days: [7, 365],
    adaptive_weekday_window_weeks: [4, 12]
  };
  // v3.74（用户 m00024 第 4-d 条）：「每轮最多调几个点」太长，把这一行读作「每轮调整 2%」。
  // 只改这张表上的显示名，schema 里的键名与说明不动（后端照旧按 adaptive_step 读）。
  var ADAPTIVE_NAME = { adaptive_step: "每轮调整", adaptive_tune_minutes: "调参间隔" };
  function adaptiveItemsHtml(){
    // 原来「动态调整」列标题上的那个开关（切 trigger_mode=adaptive）随整组撤掉，
    // 挪到这一行最前面——不然页面上再没有入口能切到动态模式。
    var h = "<span class='ad-item ad-mode' data-arow='dynamic'><span class='ad-lb'>动态调整</span>" +
            "<label class='sw2'><input type='checkbox' data-adtrg='1' aria-label='动态调整'" +
            (ADAPTIVE_PAUSED ? " disabled" : "") + " /><span class='tr' data-on='开启' data-off='关闭'></span></label></span>";
    ADAPTIVE_ROWS.forEach(function(it){
      var f = schemaCache[it.k];
      if(!f) return;
      var v = configCache ? configCache[it.k] : null;
      var tip = f.hint || "";
      h += "<span class='ad-item' data-arow='" + esc(it.k) + "' title='" + esc(tip) + "'>" +
           "<span class='ad-lb'>" + esc(ADAPTIVE_NAME[it.k] || nameOf(it.k, f)) + "</span>" +
           "<span class='ad-ctl'>" + fieldControl(it.k, f, v, it.unit, ADAPTIVE_LIM[it.k]) + "</span>" +
           (it.sub ? "<span class='ad-sub'>" + esc(it.sub) + "</span>" : "") + "</span>";
    });
    // v3.72（用户第 9 条）：这一行读作「使用星期数据 [8] 周 [开关]」——数字框在开关左边，
    // 开关关着时框压暗（点开关才解灰，见 renderAdaptiveRow）。
    var fb = schemaCache["adaptive_weekday_bucket"];
    if(fb){
      // 插件还没热重载时，运行中的 schema 里没有这个新键；给个兜底，别把整个框省掉（默认 8 周）。
      var fw = schemaCache["adaptive_weekday_window_weeks"] || { type: "integer", default: 8 };
      var onW = !!(configCache && configCache["adaptive_weekday_bucket"]);
      var wv = (configCache && configCache["adaptive_weekday_window_weeks"] != null) ? configCache["adaptive_weekday_window_weeks"] : 8;
      // v3.74（用户 m00024 第 4-d 条）：「使用星期数据」是另一个功能（按星期分桶统计），
      // 前面加一道竖线跟「每轮调整 / 数据使用」分开。
    h += "<span class='ad-item ad-sep' data-arow='adaptive_weekday_bucket'>" +
           "<span class='ad-lb'>" + esc(nameOf("adaptive_weekday_bucket", fb)) + "</span>" +
           "<span class='ad-ctl" + (onW ? "" : " dimv") + "' data-adwk='1'>" +
             (fw ? fieldControl("adaptive_weekday_window_weeks", fw, wv, "周",
                                ADAPTIVE_LIM["adaptive_weekday_window_weeks"]) : "") +
           "</span>" +
           swPill("adaptive_weekday_bucket", onW, "开启", "关闭", fb.hint || "") + "</span>";
    }
    h += "<span class='ad-warn'>" +
         (ADAPTIVE_PAUSED ? "动态调整已暂停，保留原设置，曲线按手动概率执行" :
          "⚠ 当前模式收益较低，不建议花精力调整，以后可能会重做") + "</span>";
    return h;
  }
  function paintAdaptiveRow(){
    var box = document.getElementById("bd-adaptive");
    if(!box) return;
    var on = bandsActive();
    var dyn = on && (trgVal() === "adaptive");
    // v3.81（用户 m02645 图3 第二点）：动态调整关掉之后，这一行后面几项（每轮调整 / 数据使用 /
    // 使用星期数据）全部压暗——它们只在动态调整接管时生效，亮着会让人以为还在调。
    // 只压暗、不禁用：允许先把参数备好再开；开关本身不压，否则没法再打开。
    Array.prototype.forEach.call(box.querySelectorAll(".ad-item[data-arow]"), function(it){
      // 开关那一项（data-arow=dynamic）不压暗，否则关掉之后开关自己也灰着看不清
      it.classList.toggle("dimv", !dyn && it.getAttribute("data-arow") !== "dynamic");
    });
    box.classList.toggle("dim", !on);
    if(ADAPTIVE_PAUSED){
      box.querySelectorAll("input[data-k]").forEach(function(input){ input.disabled = true; });
    }
    var sw = box.querySelector("input[data-adtrg]");
    if(sw){
      sw.checked = dyn;
      sw.disabled = ADAPTIVE_PAUSED || !on;
    }
  }
  var bandStatsData = null, bandStatsSeq = 0, bandStatsAfterSave = null;
  function bandStatOf(b){
    var st = bandStatsData;
    if(!st || st.sid !== scopeSid || !st.bands || !st.bands.length) return null;
    var i, x;
    for(i = 0; i < st.bands.length; i++){
      x = st.bands[i];
      if(Number(x.s) === b.s && Number(x.e) === b.e) return x;
    }
    var mid = (b.s + b.e - 1) / 2;
    for(i = 0; i < st.bands.length; i++){
      x = st.bands[i];
      if(mid >= Number(x.s) && mid < Number(x.e)) return x;
    }
    return null;
  }
  function bandShownP(b, dynamic){
    if(b.rest) return bandRestProb();
    if(ADAPTIVE_PAUSED) return b.v;
    if(dynamic == null) dynamic = trgVal() === "adaptive" && bandsActive();
    if(!dynamic) return b.v;
    // 近似匹配可以借用历史计数，不能套用另一段或上次设置的调参值。
    var st = bandStatOf(b);
    if(!st || !st.tuned || st.rest || st.p == null || Number(st.s) !== b.s ||
       Number(st.e) !== b.e || Number(st.v) !== b.v) return b.v;
    var p = Number(st.p);
    return isFinite(p) ? Math.round(p) : b.v;
  }
  // 用户 m03323：开了「使用星期数据」之后，动态调整面板要一天一行地看数据。
  // 这里把 /band-stats?week=1 的 week 数组摆成 [周一 .. 周日]，
  // 每格 = 这个时段在那一天的平均（没统计到就是 null）。
  function bandWeekRows(b){
    var d = bandStatsData;
    if(!d || !Array.isArray(d.week) || !d.week.length) return null;
    var out = [null, null, null, null, null, null, null], j, k;
    var mid = (b.s + b.e - 1) / 2;
    for(j = 0; j < d.week.length; j++){
      var w = d.week[j] || {};
      var wd = Number(w.wd);
      if(!(wd >= 0 && wd <= 6)) continue;
      var rows = w.bands || [], hit = null;
      for(k = 0; k < rows.length; k++){
        if(Number(rows[k].s) === b.s && Number(rows[k].e) === b.e){ hit = rows[k]; break; }
      }
      if(!hit){
        for(k = 0; k < rows.length; k++){
          if(mid >= Number(rows[k].s) && mid < Number(rows[k].e)){ hit = rows[k]; break; }
        }
      }
      out[wd] = { row: hit, days: Number(w.days) || 0, active: Number(w.active_days) || 0 };
    }
    return out;
  }
  // 这一天在这个时段有没有东西可看：没统计到、或那天这个时段压根没人说话，
  // 都当空着（显示「—」并压暗）——「0 条 · 0 次」既不中看也不说明问题。
  function weekCellEmpty(info){
    if(!info || !info.row) return true;
    var r = info.row;
    return !(Number(r.m_day) > 0) && !(Number(r.t_day) > 0);
  }
  function weekCellText(info){
    if(weekCellEmpty(info)) return "—";
    var r = info.row;
    return bpNum(r.m_day, " 条") + " · " + bpNum(r.t_day, " 次触发") +
           " · " + bpNum(r.r_day, " 次回复") + " · " + bpNum(r.reply_rate, "%");
  }
  // 面板开着的时候统计才回来（第一次打开一定是先弹面板、后到数据）：只回填数据格，
  // 不重画面板——重画会把已经输了一半的数字清掉。
  function refreshWeekCells(){
    var pop = document.getElementById("bd-pop");
    if(!pop || !pop.getAttribute("data-wk")) return;
    var idx = Number(pop.getAttribute("data-wk-idx"));
    var b = bandBands && bandBands[idx];
    if(!b) return;
    var rows = bandWeekRows(b);
    Array.prototype.forEach.call(pop.querySelectorAll("[data-wdat]"), function(el){
      var wd = Number(el.getAttribute("data-wdat"));
      var info = rows ? rows[wd] : null;
      el.textContent = weekCellText(info);
      el.classList.toggle("none", weekCellEmpty(info));
      el.title = weekCellEmpty(info)
        ? "这一天在这个时段还没有统计到数据"
        : ("这一天在这个时段统计了 " + info.days + " 天（其中有消息的 " + info.active + " 天）");
    });
  }
  function loadBandStats(){
    var seq = ++bandStatsSeq, sid = scopeSid;
    var wantWk = !ADAPTIVE_PAUSED && !!(configCache && configCache["adaptive_weekday_bucket"]);
    var q = [];
    if(scopeSid) q.push("sid=" + encodeURIComponent(scopeSid));
    if(wantWk) q.push("week=1");
    var url = API + "/band-stats" + (q.length ? ("?" + q.join("&")) : "");
    get(url).then(function(d){
      if(seq !== bandStatsSeq || sid !== scopeSid) return;
      bandStatsData = (d && d.ok) ? d : null;
      refreshBandBox();
      refreshWeekCells();
    }).catch(function(){
      if(seq !== bandStatsSeq || sid !== scopeSid) return;
      bandStatsData = null;
      refreshBandBox();
    });
  }
  // v3.73（用户 m24640 第 5 条）：曲线模式的休息时段改成「段上的月亮标记」——
  // 不再有开关与起止时间，只剩一个「休息概率」（点了月亮的段按这个概率掷骰）。
  function bandRestProb(){
    var n = Number(configCache && configCache["band_rest_probability"]);
    if(!isFinite(n)){
      var f = schemaCache && schemaCache["band_rest_probability"];
      n = Number(f && f.default);
    }
    if(!isFinite(n)) n = 2;
    return Math.max(0, Math.min(100, Math.round(n)));
  }
  function bandsBlockHtml(){
    var bands = parseBands(String((configCache && configCache.time_bands) || ""));
    return "<input type='hidden' id='bands-val' data-k='time_bands' value='" +
           esc(JSON.stringify(bands)) + "'>" +
           "<div class='bandbox' id='bandbox'>" +
           // v3.74（用户 m00024 第 4-c / 4-e 条）：说明压成一句（具体用法挪到图下面带符号的条目里），
           // 右边加一个「隐藏划分」开关——只想看曲线时把色块、分界线、月亮全收起来。
           "<div class='bd-head'>" +
           "<div class='bd-hint'>一天切 48 格（每格 30 分钟），整条时间轴连续铺满，每段一个触发概率。" +
           "改完自动保存。</div>" +
           // v3.75（用户本轮第 2 条）：右边一列两个控件——「曲线」下拉（勾哪条画哪条，默认全勾）
           // 摆在「隐藏划分」开关左边，顺序就是用户要的「下拉 → 隐藏划分」。
           "<div class='bd-head-actions'><div class='bd-curves'>" +
             "<button type='button' class='bd-cbtn' id='bd-cur-btn' title='这张图要画哪几条曲线'>曲线 ▾</button>" +
             "<div class='bd-cmenu' id='bd-cur-menu' hidden>" +
               "<label><input type='checkbox' data-cur='u'" + (bandShow.u ? " checked" : "") +
                 "><span class='dot u'></span>用户消息</label>" +
               "<label><input type='checkbox' data-cur='b'" + (bandShow.b ? " checked" : "") +
                 "><span class='dot b'></span>bot 回复</label>" +
             "</div>" +
           "</div>" +
           "<label class='sw2 bd-hide' title='只留曲线：藏起时间段色块、分界线与月亮'>" +
             "<span class='bd-hide-label'>隐藏划分</span>" +
             "<input type='checkbox' id='bd-hide-seg'><span class='tr' data-on='开启' data-off='关闭'></span></label>" +
           "</div></div>" +
           "<div class='bd-scroll' id='bd-scroll'><div id='bd-track'>" +
             // Y 轴刻度尺搬到图外面左侧单独一列，第一段的月亮按钮不再被它压住 / 挤歪。
             "<div class='bd-plot'>" +
               "<div class='bd-ys' id='bd-ys'></div>" +
               "<div class='bd-chart' id='bd-chart'></div>" +
               "<div class='bd-axis' id='bd-axis'></div>" +
             "</div>" +
           "</div></div>" +
           "<div class='bd-list' id='bd-list'></div>" +
           // v3.71（用户第 7 条）：动态调整那几项平铺在曲线说明下面一行
           "<div class='bd-adaptive' id='bd-adaptive'></div>" +
           "</div>";
  }
  function bandRestButton(band, idx){
    var state = band.rest ? "休息开启" : "休息关闭";
    var label = slotTime(band.s) + "–" + slotTime(band.e) + " " + state;
    var icon = band.rest
      ? "<path d='M19.8 14.2A8.7 8.7 0 0 1 9.8 4.2a8.7 8.7 0 1 0 10 10Z' fill='currentColor'/>"
      : "<circle cx='12' cy='12' r='4'/><path d='M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5'/>";
    return "<button type='button' class='bd-moon' data-moon='" + idx +
      "' title='" + label + "' aria-label='" + label + "' aria-pressed='" + !!band.rest + "'>" +
      "<svg class='bd-moon-icon' aria-hidden='true' viewBox='0 0 24 24' width='13' height='13' " +
      "fill='none' stroke='currentColor' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'>" +
      icon + "</svg><span>" + state + "</span></button>";
  }
  function layoutBandRest(chart){
    // 先还原完整内容，避免缩放回来时量到上一轮隐藏的按钮或胶囊。
    var buttons = Array.from(chart.querySelectorAll(".bd-seg .bd-moon"));
    var widths = buttons.map(function(button){ return button.parentElement.getBoundingClientRect().width; });
    buttons.forEach(function(button, idx){
      var seg = button.parentElement;
      button.classList.remove("compact");
      seg.classList.remove("tiny", "no-tag");
      seg.classList.toggle("no-times", widths[idx] < 88);
    });
    var sizes = buttons.map(function(button){
      return {full:button.offsetWidth + 8, pill:button.parentElement.querySelector(".bd-tag").offsetWidth + 8};
    });
    buttons.forEach(function(button, idx){
      var width = widths[idx], size = sizes[idx], compact = width < size.full;
      var tiny = width < 40; // 32px 图标按钮，左右各留 4px
      button.classList.toggle("compact", compact);
      button.parentElement.classList.toggle("tiny", tiny);
      button.parentElement.classList.toggle("no-tag", tiny || width < size.pill);
    });
  }
  function spreadBandTags(chart){
    if(!chart) return;
    // 这块图在没切到「聊天决策」时是 display:none，量出来全是 0——等它第一次有宽度
    // 再量一次（ResizeObserver 在 0 → 有宽度时正好触发）。
    if(!chart._bdRo && typeof ResizeObserver === "function"){
      chart._bdRo = new ResizeObserver(function(){ spreadBandTags(chart); });
      chart._bdRo.observe(chart);
    }
    if(!chart.offsetWidth) return;
    layoutBandRest(chart);
  }
  function bandSegmentTools(b, idx, count, yMax, dynTag){
    var range = slotTime(b.s) + "–" + slotTime(b.e);
    var state = b.rest ? "休息开启" : "休息关闭";
    var y = (100 - b.v / yMax * 100).toFixed(1);
    var color = b.rest ? "#6366f1" : bandTint(idx);
    var cls = b.rest ? " rest" : (dynTag ? " dyn" : "");
    var tip = b.rest ? " title='" + esc("休息时段：只按 " + b.v + "% 回，跟段概率无关；点一下改休息概率") + "'" : "";
    return bandRestButton(b, idx) +
      "<button type='button' class='bd-edit' data-edit='" + idx + "' aria-haspopup='dialog'" +
        " aria-label='编辑 " + range + "，" + state + "，概率 " + b.v + "%'></button>" +
      "<div class='bd-pair' style='--prob-y:" + y + "%'>" +
        "<button type='button' class='bd-del' data-del='" + idx + "' aria-label='删除 " + range + "'" +
          (count > 1 ? "" : " disabled") + ">" +
          "<svg viewBox='0 0 16 16' width='12' height='12' aria-hidden='true'>" +
          "<path d='M3.2 4.6h9.6M6.4 4.6V3.1h3.2v1.5M4.7 4.6l.55 8.1h5.5l.55-8.1' " +
          "fill='none' stroke='currentColor' stroke-width='1.3' stroke-linecap='round' " +
          "stroke-linejoin='round'/></svg></button>" +
        "<div class='bd-tag" + cls + "' data-seg='" + idx + "'" + tip +
          " style='color:" + color + ";border-color:" + color + "'>" + (b.rest ? "☾ " : "") + b.v + "%</div>" +
      "</div>";
  }
  function paintBandChart(){
    var chart = document.getElementById("bd-chart");
    if(!chart || !bandBands) return;
    var axis = document.getElementById("bd-axis");
    // Y 轴刻度尺挂在 #bd-chart 外面左侧的 #bd-ys 上（见 bandsBlockHtml），不再写进图里。
    var ys = document.getElementById("bd-ys");
    var list = document.getElementById("bd-list");
    var dynTag = (trgVal() === "adaptive") && bandsActive();
    // 曲线、胶囊和悬停共用当前概率，不能把休息值或调参值写回原始段。
    var bands = bandBands.map(function(b){
      return Object.assign({}, b, {v: bandShownP(b, dynTag)});
    });
    var yMax = bandsYMax(bands);
    // v3.74（用户 m00024 第 4-e 条）：隐藏划分时只留曲线（消息量折线 + 概率阶梯线 + 刻度），
    // 色块 / 分界手柄 / 概率胶囊全部由 .no-seg 藏起来。
    chart.classList.toggle("no-seg", !!bandHideSeg);
    // v3.75（用户本轮第 2 条）：两条曲线共用一把尺子（取两个峰值的较大者），
    // 左边 Y 轴的刻度也按这把尺子标，读数才跟线的位置对得上。
    var uMax = 1, bMax = 1;
    (bandSlots || []).forEach(function(n){ if(n > uMax) uMax = n; });
    (bandBotSlots || []).forEach(function(n){ if(n > bMax) bMax = n; });
    var sMax = Math.max(1, bandShow.u ? uMax : 1, bandShow.b ? bMax : 1);
    var html = "<div class='bd-grid'>";
    for(var i = 0; i < BAND_SLOTS; i += 2){
      html += "<span style='left:" + (i / BAND_SLOTS * 100) + "%'></span>";
    }
    html += "</div>";
    // 横向刻度线 + 左侧 Y 轴刻度尺（单位＝条数，7 天累计到这一格）
    var hgHtml = "", ysHtml = "";
    for(var k = 0; k <= 4; k++){
      var kv = Math.round(sMax * k / 4);
      var ky = 100 - kv * 94 / sMax;
      if(kv > 0) hgHtml += "<span style='top:" + ky.toFixed(2) + "%'></span>";
      ysHtml += "<span style='top:" + Math.min(97.5, ky).toFixed(2) + "%'>" + kv + "</span>";
    }
    html += "<div class='bd-hgrid'>" + hgHtml + "</div>";
    if(bandShow.u) html += bandsLineSvg(bandSlots, "bd-line", sMax);
    if(bandShow.b && bandBotSlots) html += bandsLineSvg(bandBotSlots, "bd-line bot", sMax);
    // 每段自带操作区；最短时段不能撑开全天的 48 格。
    bands.forEach(function(b, idx){
      var l = b.s / BAND_SLOTS * 100, wd = (b.e - b.s) / BAND_SLOTS * 100;
      // v3.73（用户 m24640 第 5 条）：休息段在段右上角挂一个月亮（点一下切换）
      var cls = "bd-seg" + (idx === bandSel ? " on" : "") + (b.rest ? " rest" : "");
      html += "<div class='" + cls + "' data-seg='" + idx +
              "' style='left:" + l + "%;width:" + wd + "%'>" +
              "<i class='bd-fill2' style='background:" + bandTint(idx) + "'></i>" +
              bandSegmentTools(b, idx, bands.length, yMax, dynTag) +
              "<span class='bd-time' style='left:2px'>" + slotTime(b.s) + "</span>" +
              "<span class='bd-time' style='right:2px'>" + slotTime(b.e) + "</span>" +
              "</div>";
    });
    html += bandsStepSvg(bands, yMax, "bd-prob");
    bands.forEach(function(b, idx){
      if(idx > 0) html += "<div class='bd-handle' data-edge='" + idx + "' style='left:" +
                          (b.s / BAND_SLOTS * 100) + "%'></div>";
    });
    // v3.70（用户 m21533 第 4 条）：鼠标停在图上时显示的竖虚线（要切开的位置）
    html += "<div class='bd-cut' id='bd-cut' hidden></div>";
    // v3.75（用户本轮第 1 条）：Y 轴刻度尺不再塞进图里，改写到图左边的 #bd-ys（top% 算法不变，仍跟 .bd-hgrid 对齐）
    if(ys) ys.innerHTML = ysHtml;
    html += "<div class='bd-tip' id='bd-tip' hidden></div>";
    chart.innerHTML = html;
    spreadBandTags(chart);
    if(axis){
      var ah = "";
      for(var h = 0; h <= 24; h += 3){
        var pos = h === 24 ? "right:0" : "left:" + (h / 24 * 100) + "%";
        ah += "<span style='" + pos + "'>" + slotTime(h * 2) + "</span>";
      }
      axis.innerHTML = ah;
    }
    // v3.69（用户 m21003 第 6 条）：列表里的「切分 / 删除」按钮撤掉了（用户说点了没用），
    // 概率改成在图上点胶囊改、双击段内切分、拖分界合并；这里只留一行汇总。
    if(list){
      // v3.70（用户 m21533 第 4 条）：底部那一行改成左侧的曲线用法注释（原来这里写休息时段）。
      // v3.74（用户 m00024 第 4-c 条）：用法说明从一整段灰字拆成带符号的条目，一条一件事。
      if(bandHideSeg){
        // v3.75（用户本轮第 1 条）：隐藏之后最想问的是「这一格到底多少条」，所以这里直接把
        // 悬停读数写在说明里，别让人再去找。
        list.innerHTML = "<div class='bd-helps'><span class='bd-help'>" +
          "<b>◎</b>划分已隐藏——只显示曲线；鼠标停在图上任意位置＝看那 30 分钟有多少条。" +
          "要把色块 / 分界线 / 月亮放回来，把右上角「隐藏划分」关掉。</span></div>";
      }else{
        list.innerHTML = "<div class='bd-helps'>" +
          // 用户 m13960 图4：这一行说明精简成一句一件事，去掉重复的「点一下」「这一段」。
          "<span class='bd-help'><b>✂</b>点格线＝切开</span>" +
          "<span class='bd-help'><b>⇔</b>拖圆点＝移分界</span>" +
          "<span class='bd-help'><b>%</b>点数字＝改概率</span>" +
          "<span class='bd-help'><b>☾</b>点段内按钮＝切休息</span>" +
          "<span class='bd-help'><b>🗑</b>点胶囊上方垃圾桶＝删这段</span>" +
          "<span class='bd-help'><b>◷</b>悬停＝看起止</span>" +
          "</div>";
      }
    }
  }
  // 底图数据（近 7 天分布）在 loadHours 回来后重画一次；没有内联块时直接跳过
  function refreshBandBox(){ paintBandChart(); }
  // v3.71（用户第 2 条前半）：以前点胶囊是把裸 <input> 塞进胶囊里（用户嫌丑，说太简陋），
  // 改成在胶囊下面弹一张小卡片：普通模式改这一段的概率，动态模式看这一段的时段统计并设目标。
  function closeBandPop(){
    var el = document.getElementById("bd-pop");
    if(el && el.parentNode) el.parentNode.removeChild(el);
    var mk = document.getElementById("bd-mask");
    if(mk && mk.parentNode) mk.parentNode.removeChild(mk);
  }
  function bpNum(v, unit){
    var n = Number(v);
    if(v === null || v === undefined || !isFinite(n)) return "—";
    return String(Math.round(n * 10) / 10) + (unit || "");
  }
  function openChipInput(chips){
    var inp = chips.querySelector(".chip-in"), add = chips.querySelector(".chip-add");
    if(!inp) return;
    inp.hidden = false;
    if(add) add.hidden = true;
    try{ inp.focus(); }catch(e){}
  }
  function closeChipInput(inp){
    if(!inp) return;
    inp.value = "";
    inp.hidden = true;
    var add = inp.parentNode && inp.parentNode.querySelector(".chip-add");
    if(add) add.hidden = false;
  }
  // v3.50（用户 m06761 第 7 条）：管理员那一行的两个输入框——回车加入、Esc 收起，
  // 跟外号那个输入框一个手感（键名带 ad- 前缀，别人扫 .chip-in 时不会误认）。
  function adminFormOf(node){
    return (node && node.closest) ? node.closest(".adform") : null;
  }
