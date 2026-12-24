  var ctxDecisionsInFlightSid = "";
  // 用户 m17375 第 5 条：决策记录后台预取过一次的会话，别重复预取。
  var ctxDecPrefetched = "";

  function fmtFlowDur(ms){
    ms = Number(ms) || 0;
    if(!ms) return "";
    if(ms < 1000) return ms + "ms";
    return (ms / 1000).toFixed(1) + "s";
  }
  function fmtFlowBytes(n){
    n = Number(n) || 0;
    if(!n) return "";
    return (n / 1024).toFixed(1) + " KB";
  }
  function flowStatusText(s){
    s = String(s || "").toLowerCase();
    if(s === "done" || s === "completed") return "完成";
    if(s === "error" || s === "failed") return "出错";
    if(s === "stopped" || s === "cancelled") return "已停止";
    if(s === "running") return "进行中";
    return s || "未知";
  }


  // 用户 m07898：主模型失败切备用时，主模型那条真实报错以前会被备用成功的结果盖掉，
  // 记录页只剩一个「备用」徽标，看不出为什么换。这里把它并进保留的「决策理由」悬停说明。
  function decModelErrTip(r){
    var list = Array.isArray(r.model_errors) ? r.model_errors : [];
    var parts = [];
    list.forEach(function(it){
      if(!it) return;
      var err = String(it.error || "").trim();
      if(!err) return;
      // 2026-12-18：谁报的错要一眼看清（主模型还是备用、哪家渠道哪个模型）。
      var via = String(it.via || "");
      var tag = via === "fallback" ? "备用模型" : (via === "main" ? "主模型" : "");
      var nm = String(it.model || "").trim();
      var pv = String(it.provider || "").trim();
      var name = (pv && nm && pv !== nm) ? (pv + " / " + nm) : (nm || pv);
      var who = (tag && name) ? (tag + " " + name) : (name || tag || "模型");
      parts.push(who + "：" + err.slice(0, 200));
    });
    return parts.join("；");
  }

  // 用户 m17383 图5：失败时把后端留下的真实原因压成一行，写进决策理由 / 回复内容。
  function failReasonText(r){
    if(!r || !r.failed) return "";
    var e = r.error;
    if(e && typeof e === "object"){
      try { e = JSON.stringify(e); } catch(_e){ e = String(e); }
    }
    return String(e == null ? "" : e).replace(/\s+/g, " ").trim();
  }

  // 用户 m00669（2026-12-07）：窗口条数按真实进入上下文的条数算——
  // 窗口里的 bot 回复、决策注记都算，待发也算；只把按条注入的中期摘要排除。
  function realWindowCount(r){
    var sn = Number(r.window_summary_n) || 0;
    var total;
    if(typeof r.window_total === "number"){
      total = r.window_total;
    } else if(typeof r.window_counted === "number"){
      total = Math.max(0, r.window_counted - sn);
    } else if(typeof r.window_user === "number"){
      total = r.window_user;
    } else {
      total = 0;
    }
    var pend = (typeof r.window_pending_count === "number")
      ? (Number(r.window_pending_count) || 0)
      : (Number(r.window_pending_user) || 0);
    return Math.max(0, (Number(total) || 0) + pend);
  }

  function decisionConcl(r){
    if(r.failed){
      return "<span class='dcon bad'>决策失败</span>";
    }
    if(r.smart_trim_forced){
      return "<span class='dcon force'>强制裁切</span>";
    }
    if(r.decision_reply){
      // 用户 m35302：建议回复之后没等到回复请求 —— 结论照旧写「建议回复」（那确实是它判的），
      // 后面挂个红标，别让人以为这条回复成功发出去了。分不清失败还是空输出，都算失败。
      var _rs = String(r.reply_state || "");
      if(_rs === "missing"){
        return "<span class='dcon'>建议回复</span> <span class='tag bad'>失败</span>";
      }
      // 跑了、但什么都没产出，这是空回复，跟出错分开写。
      if(_rs === "empty"){
        return "<span class='dcon'>建议回复</span> <span class='tag neutral'>空回复</span>";
      }
      return "<span class='dcon'>建议回复</span>";
    }
    var sticker = decisionStickerResult(r);
    if(sticker) return decisionStickerHtml(sticker);
    return "<span class='dcon no'>建议不回</span>";
  }

  function decisionTrendOf(items){
    var all = (items || []).filter(function(x){
      return !!(x && x.name && String(x.outcome || "") === "decision");
    });
    // 判要回只等最终回复快照，决策记录自身不另占窗口快照柱。
    var shown = all.filter(function(x){ return !x.decision_reply; });
    return {items: shown, folded: Math.max(0, all.length - shown.length)};
  }
  // v3.94（用户 m08398 图4/图5）：决策快照的 ③ 要跟回复记录同一种长相，一条条摆出来。
  // 后端存的 transcript 是一行一条（bot 自己以前说过的话前面带【名字】），这里还原成消息。
  // 2026-11-08（J）：名字从写死的【我】改成它在这个会话里的昵称，所以这里认任意【…】开头；
  // 老记录里的【我】同样落进这条规则，不用另开分支。
  function decTranscriptLines(r){
    var ups = (Array.isArray(r.user_prompt_parts) ? r.user_prompt_parts : [])
                .map(function(x){ return (x && x.text) || ""; })
                .filter(function(t){ return t.trim(); });
    var txt = ups.length ? ups.join("\n") : String(r.user_prompt || "");
    var out = [];
    String(txt).split("\n").forEach(function(line){
      var t = line.replace(/\s+$/, "");
      if(!t.trim()) return;
      var m = t.match(/^【[^】]{0,24}】\s?([\s\S]*)$/);
      if(m) out.push({role: "assistant", text: m[1]});
      else out.push({role: "user", text: t});
    });
    return out;
  }

  // v4.87 手机适配：窄屏把表格画成卡片，每格用 ::before 显示列名。
  // 列名直接从表头 <th> 的文本取，不另写一份文案——表头改了这里自动跟着变。

  // 用户 m11430：日期以前在 1839px 就藏了，那时时间列还有 22px 余量。改成按实测判断——
  // 时间列扣掉内边距后余量不足 3px 才藏日期；不够时先从「回复内容 / 决策理由」那列借（它本来就是
  // 省略号列，少一点只是截得更短），借不出来才藏日期。卡片布局（≤1000）不参与。
  var _fitTimeTimer = 0;
  // 这一列所有行里最宽的那条超出格子多少（>0 就是压到隔壁格了）。
  function _worstOver(rows, idx){
    var w = 0;
    for(var k = 0; k < rows.length; k++){
      var c = rows[k].children[idx];
      if(!c) continue;
      var s = getComputedStyle(c);
      var p = (parseFloat(s.paddingLeft) || 0) + (parseFloat(s.paddingRight) || 0);
      var rg = document.createRange();
      rg.selectNodeContents(c);
      var o = rg.getBoundingClientRect().width + p - c.clientWidth;
      if(o > w) w = o;
    }
    return w;
  }
  // 用户 m01379：命中预估 / 缓存命中 两格以前在 1568 宽就折成「2 步 / 58.9%」两行，
  // 而旁边好几列还有 20–46px 空隙。规则改成：先把所有列的空隙（≥3px 才算）收回来补给
  // 装不下的列，收光了还装不下才隐藏「N 步」前缀——窄屏顶多省略步数，不换行。
  // 同一次 fitCols 里同一列的内边距必然一样（CSS 按列统一），按列下标缓存，
  // 免得每个格子都调一次 getComputedStyle。缓存只在单次 fitCols 内有效——
  // 换主题 / 字号会改内边距，跨调用缓存会读到旧值。
  var _fitPadCache = null;
  function _padOf(td, col){
    if(_fitPadCache && col !== undefined && _fitPadCache[col] !== undefined) return _fitPadCache[col];
    var s = getComputedStyle(td);
    var p = (parseFloat(s.paddingLeft) || 0) + (parseFloat(s.paddingRight) || 0);
    if(_fitPadCache && col !== undefined) _fitPadCache[col] = p;
    return p;
  }
  // 用户 m31994：表头里的 <wbr> 会把 Range 拆成几段，getBoundingClientRect() 只回其中
  // 一段的宽（「命中预估」量成 24，实际 48），于是那列被判「有余量」不再补给，表头只好折行。
  // 克隆一份到不可见容器里量，拿到的才是整条表头的自然宽。
  function _thNaturalW(th, probe){
    var c = th.cloneNode(true);
    c.style.whiteSpace = "nowrap";
    c.style.width = "auto";
    c.style.minWidth = "0";
    c.style.maxWidth = "none";
    c.style.display = "inline-block";
    probe.appendChild(c);
    var w = c.getBoundingClientRect().width;
    probe.removeChild(c);
    return w;
  }
  // 每一列所有行里最宽的那条自然宽（含内边距）。量的时候给整张表挂 .measuring，
  // 让所有格子连同里面的小标签（token 格的「N 步」胶囊）都按 nowrap 排：
  // 已经折行的格子直接量出来就是格子宽，看不出「其实装不下」。
  // 同一次 fitCols 里，表格挂的类（steps-off / tprob-off / hide-date / vol-wrap / res-wrap）
  // 没变时，14 列的自然宽完全一样——算一次就够，别每问一次都重排 N 行 × 14 格。
  var _fitNeedCache = null;
  function _needAll(rows, n){
    // .tbl 是包着 <table> 的滚动容器，类要挂在它身上 CSS 才匹配得到。
    var tbl = rows[0].closest(".tbl") || rows[0].closest("table");
    var need = [], i, k;
    if(!tbl) return need;
    var sig = "";
    if(_fitNeedCache){
      sig = (tbl.classList.contains("steps-off") ? "s" : "") +
            (tbl.classList.contains("tprob-off") ? "t" : "") +
            (tbl.classList.contains("hide-date") ? "d" : "") +
            (tbl.classList.contains("vol-wrap") ? "v" : "") +
            (tbl.classList.contains("res-wrap") ? "r" : "");
      var hit = _fitNeedCache[sig];
      if(hit && hit.length >= n) return hit.slice(0, n);
    }
    tbl.classList.add("measuring");
    // 用户 m31994：表头也要算进自然宽——「思考」这类列数据只有「中」一个字，
    // 只量数据格会把列压到 23px，表头两个汉字只好折行或溢出。
    var ths = tbl.querySelectorAll("thead th");
    // 表头单独量：挂个脱离流的容器（见 _thNaturalW），放进 .tbl 里让 padding / 字号照样命中。
    var probe = null;
    if(ths.length){
      var host = (tbl.tagName === "TABLE") ? (tbl.parentNode || document.body) : tbl;
      probe = document.createElement("div");
      probe.style.cssText = "position:absolute;left:-99999px;top:0;width:auto;height:auto;visibility:hidden;pointer-events:none;";
      host.appendChild(probe);
    }
    for(i = 0; i < n; i++){
      var w = 0;
      for(k = 0; k < rows.length; k++){
        var c = rows[k].children[i];
        if(!c) continue;
        var rg = document.createRange();
        rg.selectNodeContents(c);
        var m = rg.getBoundingClientRect().width + _padOf(c, i);
        if(m > w) w = m;
      }
      if(ths[i] && probe){
        var mh = _thNaturalW(ths[i], probe);
        if(mh > w) w = mh;
      }
      need[i] = w;
    }
    if(probe && probe.parentNode) probe.parentNode.removeChild(probe);
    tbl.classList.remove("measuring");
    if(_fitNeedCache) _fitNeedCache[sig] = need.slice();
    return need;
  }
  function _cwOf(rows, idx){
    var c = rows[0].children[idx];
    return c ? c.clientWidth : 0;
  }
  // 把还有 ≥3px 空隙的列收回来，补给装不下的列。第 3、5 列是省略号列（回复内容 / 回复模型），
  // 本来就该截断，不参与；时间列有自己的 hide-date 逻辑，也不参与。
  function _reclaim(rows, ths, borrow){
    var n = ths.length, i, k;
    var deficit = [], pool = [];
    var need = _needAll(rows, n);
    for(i = 0; i < n; i++){
      // 时间列平时不参与（有自己的 hide-date 逻辑）；藏了日期之后它就有富余，可以补给缺的列。
      if(i === 2 || i === 4) continue;
      if(i === 0 && !rows[0].closest(".tbl").classList.contains("hide-date")) continue;
      var cw = _cwOf(rows, i);
      // need 和 clientWidth 都含内边距，直接比；别拿扣过内边距的 inner 去减，会多算一份 padding。
      if(need[i] > cw) deficit.push({i: i, d: need[i] - cw, cw: cw});
      else if(cw - need[i] >= 3) pool.push({i: i, s: cw - need[i] - 3, cw: cw});
    }
    if(!deficit.length) return need;
    var total = 0, avail = 0;
    for(k = 0; k < deficit.length; k++) total += deficit[k].d;
    for(k = 0; k < pool.length; k++) avail += pool[k].s;
    // 空隙不够时默认一点不动：挪一半只会让别的列也没余量，问题还在。
    // 只有调用方明确要求「借」（borrow）时，才从两个省略号列（决策理由 / 决策模型）借——
    // 它们本来就截断，少几像素只是截得更短，比把渠道列截成「WorkB…」强。
    var donors = [];
    if(avail < total){
      if(!borrow) return need;
      var short = total - avail;
      var cand = [{i: 2, floor: 60}, {i: 4, floor: 50}];
      for(k = 0; k < cand.length && short > 0; k++){
        var dcw = _cwOf(rows, cand[k].i);
        var give = Math.min(short, Math.max(0, dcw - cand[k].floor));
        if(give > 0){
          donors.push({i: cand[k].i, s: give, cw: dcw});
          avail += give;
          short -= give;
        }
      }
      // 借不出来就一点不动：挪一半只会让别的列也没余量，问题还在。
      if(short > 0) return need;
    }
    pool.sort(function(a, b){ return b.s - a.s; });
    var remain = total;
    for(k = 0; k < pool.length && remain > 0; k++){
      var t = Math.min(remain, pool[k].s);
      pool[k].take = t;
      remain -= t;
    }
    for(k = 0; k < donors.length && remain > 0; k++){
      var t2 = Math.min(remain, donors[k].s);
      donors[k].take = t2;
      remain -= t2;
    }
    for(k = 0; k < pool.length; k++){
      if(!pool[k].take) continue;
      ths[pool[k].i].style.width = Math.floor(pool[k].cw - pool[k].take) + "px";
    }
    for(k = 0; k < donors.length; k++){
      if(!donors[k].take) continue;
      ths[donors[k].i].style.width = Math.floor(donors[k].cw - donors[k].take) + "px";
    }
    for(k = 0; k < deficit.length; k++){
      ths[deficit[k].i].style.width = Math.ceil(deficit[k].cw + deficit[k].d) + "px";
    }
    return need;
  }
  // 命中预估 / 缓存命中 两格还装不下（含「N 步」前缀），或者 token 格的步数胶囊折行了。
  // need 传进来就复用，省一次重排。
  function _stepsOver(rows, need){
    if(!need) need = _needAll(rows, 13);
    return need[9] > _cwOf(rows, 9) + 0.5 ||
           need[11] > _cwOf(rows, 11) + 0.5 ||
           need[12] > _cwOf(rows, 12) + 0.5;
  }
  // 除省略号列（决策理由 / 决策模型）、时间列和体积估算（有自己的折行兜底）外，还有列装不下。
  function _overAny(rows){
    var need = _needAll(rows, 14);
    for(var i = 1; i < need.length; i++){
      if(i === 2 || i === 4 || i === 10) continue;
      if(need[i] > _cwOf(rows, i) + 0.5) return true;
    }
    return false;
  }
  function fitCols(){
    var box = document.getElementById("ctx-rounds");
    if(!box) return;
    var tbl = box.querySelector(".tbl");
    if(!tbl) return;
    var rows = tbl.querySelectorAll("tr.round-row");
    var ths = tbl.querySelectorAll("thead th");
    if(!rows.length || ths.length < 3) return;
    var cell = rows[0].children[0];
    // 面板没显示（实时窗口页签）时量不出宽度，保持上一次的判断。
    if(!cell || !cell.clientWidth) return;
    tbl.classList.remove("hide-date");
    tbl.classList.remove("tprob-off");
    tbl.classList.remove("vol-wrap");
    tbl.classList.remove("steps-off");
    tbl.classList.remove("res-wrap");
    for(var t = 0; t < ths.length; t++) ths[t].style.width = "";
    if(innerWidth <= 1000) return;
    // 单次 fitCols 的测量缓存：内边距按列、自然宽按表格状态。函数末尾清掉，
    // 不跨调用——换主题 / 字号 / 列宽后旧值就不对了。
    _fitPadCache = Object.create(null);
    _fitNeedCache = Object.create(null);
    // 用户 m01379：先把所有列的空隙收回来，收光了才允许省略 / 换行。
    var need = _reclaim(rows, ths);
    // 命中预估 / 缓存命中 还是装不下 → 隐藏「N 步」前缀（窄屏顶多省略步数，不换行），再收一次。
    if(_stepsOver(rows, need)){
      tbl.classList.add("steps-off");
      for(var t2 = 0; t2 < ths.length; t2++) ths[t2].style.width = "";
      _reclaim(rows, ths);
    }
    // 用户 m02449：触发类型的「概率」二字换行就藏掉它（只留百分比），再收一次。
    var needT = _needAll(rows, 14);
    if(needT[13] > _cwOf(rows, 13) + 0.5){
      tbl.classList.add("tprob-off");
      for(var t3 = 0; t3 < ths.length; t3++) ths[t3].style.width = "";
      _reclaim(rows, ths);
    }
    // 空隙收完、该藏的也藏了还装不下，才从两个省略号列借（它们本来就截断）。
    if(_overAny(rows)){
      for(var t4 = 0; t4 < ths.length; t4++) ths[t4].style.width = "";
      _reclaim(rows, ths, true);
    }
    // 还装不下：按用户 m02449 的建议先藏掉时间列的日期，把省下的宽度让给缺的列，再收一次。
    if(_overAny(rows)){
      tbl.classList.add("hide-date");
      for(var t5 = 0; t5 < ths.length; t5++) ths[t5].style.width = "";
      _reclaim(rows, ths, true);
    }
    // 窄到省略号列借光、日期也藏了还装不下，才让结果列折行：宁可两行，也不能压到隔壁格。
    var needR = _needAll(rows, 2);
    if(needR[1] > _cwOf(rows, 1) + 0.5) tbl.classList.add("res-wrap");
    var cs = getComputedStyle(cell);
    var pad = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
    var rng = document.createRange();
    rng.selectNodeContents(cell);
    var tw = rng.getBoundingClientRect().width;
    // 按百分比本来就够 3px 余量：不动列宽。
    if(cell.clientWidth - pad - tw < 3){
      var need = Math.ceil(tw + pad + 3);
      var delta = need - cell.clientWidth;
      var c3 = rows[0].children[2];
      var w3 = c3 ? c3.clientWidth - delta : 0;
      if(w3 >= 50){
        var base = {};
        for(var b = 1; b < rows[0].children.length; b++) base[b] = _worstOver(rows, b);
        ths[0].style.width = need + "px";
        ths[2].style.width = w3 + "px";
        // 借完还有列被挤到溢出，就放弃日期。第 3、5 列是省略号列，本来就该截断，不参与判断。
        // 只跟「借之前」比：有些格子本来就因为内容锁死一行而溢出（窗口条数里的「回退」标签、
        // 触发类型的「17.6% 概率」），那是既有排版，不该拿来否决日期。
        var bad = false;
        for(var i = 1; i < rows[0].children.length; i++){
          if(i === 2 || i === 4) continue;
          // 0.4px 这种亚像素误差肉眼看不出来，不算挤爆。
          if(_worstOver(rows, i) > Math.max(base[i] || 0, 1)){ bad = true; break; }
        }
        if(bad){
          ths[0].style.width = "";
          ths[2].style.width = "";
          tbl.classList.add("hide-date");
        }
      }else{
        tbl.classList.add("hide-date");
      }
    }
    // 体积估算：装不下就允许折行，别压到隔壁格。
    if(_worstOver(rows, 10) > 0) tbl.classList.add("vol-wrap");
    _fitPadCache = null;
    _fitNeedCache = null;
  }
  window.addEventListener("resize", function(){
    if(_fitTimeTimer) clearTimeout(_fitTimeTimer);
    _fitTimeTimer = setTimeout(fitCols, 120);
  });
  function renderCtxDecisions(items, preserveDetails){
    var box = document.getElementById("ctx-rounds");
    if(!box) return;
    box.style.display = (ctxPane === "decisions") ? "" : "none";
    if(ctxDecisionsSid === ctxSid && ctxSid) noteCtxPane("decisions", items);
    else ctxPaneStamp = null;
    if(!preserveDetails) ctxDecisionDetails = Object.create(null);
    else box.querySelectorAll("[data-detail]").forEach(function(row){
      ctxDecisionDetails[row.getAttribute("data-detail")] = row;
    });
    if(!items || !items.length){
      ctxDecisionDetails = Object.create(null);
      // 没读到当前会话的数据之前，不能把初始空数组当成“确认没有记录”。
      if(!ctxDecisionsSid || ctxDecisionsSid !== ctxSid){
        box.innerHTML = "<div class='empty'>" + esc(ctxDecisionsError || "正在读取决策记录…") + "</div>";
        return;
      }
      box.innerHTML = "<div class='empty'>还没有决策记录。决策模式开着、并且有一轮按设置触发了，才会留一条；" +
        "@ 你、点名、私聊这些直接回的轮次不经过决策。</div>";
      return;
    }
    var names = Object.create(null);
    items.forEach(function(r){ names[r.name] = true; });
    Object.keys(ctxDecisionDetails).forEach(function(name){
      if(!names[name]) delete ctxDecisionDetails[name];
    });
    // v3.94（用户 m08398 图7/图8）：列跟回复记录对齐——真模型名、token（入 / 出）、体积估算、
    // 缓存命中都补上，剩下的差异只有决策专属的「结论」和「理由」。
    // v3.98（用户 m10169 图5）：跟回复记录一样，标题行右侧补一句本页合计
    // 用户 m07111 图3：决策记录以前一屏把 100 条全画出来，底下没有任何翻页控件。
    // 跟回复记录同一套：每页 20 条，页脚同一组按钮（走势图不受影响）。
    var dTotal = items.length;
    var dPages = Math.max(1, Math.ceil(dTotal / CTX_PAGE_SIZE));
    if(ctxDecisionPage > dPages - 1) ctxDecisionPage = dPages - 1;
    if(ctxDecisionPage < 0) ctxDecisionPage = 0;
    var dStart = ctxDecisionPage * CTX_PAGE_SIZE;
    var dShown = items.slice(dStart, dStart + CTX_PAGE_SIZE);
    var dPager = "<span class='pg' data-pgpane='decisions'>" +
      "<button data-pg='first'" + (ctxDecisionPage === 0 ? " disabled" : "") + ">«</button>" +
      "<button data-pg='prev'" + (ctxDecisionPage === 0 ? " disabled" : "") + ">‹</button>" +
      "<span class='pg-i'>" + (ctxDecisionPage + 1) + " / " + dPages + "</span>" +
      "<button data-pg='next'" + (ctxDecisionPage >= dPages - 1 ? " disabled" : "") + ">›</button>" +
      "<button data-pg='last'" + (ctxDecisionPage >= dPages - 1 ? " disabled" : "") + ">»</button>" +
      "</span>";
    var dTitle = "<div class='trend-hd' style='margin-bottom:8px'><span>最近 " + items.length + " 次</span>";
    dTitle += recordPageSummary(dShown);
    // 用户 m07562 第 2 条：行尾那句「点一行看那一次读到的聊天记录」去掉。
    dTitle += "<span class='grow'></span>" + dPager + "</div>";
    var html = dTitle +
      // v4.85（用户 m10425 第 8 条）：两张记录表的列名与列序对齐——前面都是
      // 时间 / 结果 / 一格说明（决策写理由、回复写正文）/ 模型那一格。
      "<div class='tbl'><table><thead><tr><th>时间</th><th>结果</th><th class='lft'>决策<wbr>理由</th>" +
      "<th class='lft'>渠道</th>" + "<th class='lft'>决策<wbr>模型</th>" +
      "<th class='lft'>思考</th>" +
      "<th class='lft'>防抖</th>" +
      "<th class='lft'>用时</th><th class='lft'>窗口<wbr>条数</th>" +
      "<th class='lft'>token<wbr><span class='nw'>（入/出）</span></th>" +
      "<th class='lft'>体积<wbr>估算</th>" +
      "<th class='lft'>命中<wbr>预估</th><th class='lft'>缓存<wbr>命中</th>" +
      "<th class='lft'>触发<wbr>类型</th></tr></thead><tbody>";
    dShown.forEach(function(r){
      var why = String(r.decision_reason || "").replace(/\s+/g, " ").trim();
      // m01209 图3：决策词不再引导角色说什么，记录页也不再把「打算说」当结论展示。
      // 用户 m07898：切了备用就把主模型的真实报错一起挂在 tooltip 上。
      var fbWhy = decModelErrTip(r);
      // 用户 m17383 图5：失败时理由列改为失败原因；原决策理由若也有就并进悬停。
      var failWhy = failReasonText(r);
      var tip = failWhy
        ? (failWhy + (why ? "；决策理由：" + why : "") + (fbWhy ? "；" + fbWhy : ""))
        : ((why || "（模型没给理由）") + (fbWhy ? "；" + fbWhy : ""));
      var body = failWhy || why || "—";
      // 用户 m17519：理由列改成单行省略（跟回复正文列同一套 .ell），不再按字数硬截。
      // 后端 _requests_payload 把 provider:内部 ID 翻成了真名（model_label）；
      // 老记录没有这个字段就退回原来的键。
      var mlabFull = String(r.model_label || r.decision_model || "—");
      // 用户 m16262 图5：以前这里按 26 个字硬截断再折行，长名字被切成两行。
      // 现在整格只占一行、由 CSS 省略号截尾，这里直接把全名交给 .mn。
      // 用户 m00375 第 8 条：走第三方接口时决策模型只有模型名，渠道单独标在模型前面。
      var mch = String(r.model_channel || "").trim();
      var el = Number(r.decision_elapsed) || 0;
      // v4.39（用户 m20816）：决策也能看图了——结论旁边标一下这一轮真带了几张。
      // 用户 m02038 第 4 条：这一格要的是「请求里实际带了几张图」——转发实际暴露的、
      // 历史里的、待发的都算，所以优先用 payload_metrics 算出来的 image_count，
      // 老记录没有这个字段才退回决策自己数的 decision_image_count。
      var icnt = Number(r.image_count) || Number(r.decision_image_count) || 0;
      var ifb = !!r.decision_images_fallback;
      // 用最窄的写法：这一格本来就只有「30 条」几个字，塞个大徽标会把
      // 「结论 / 理由」两列挤窄（真机 1256 宽时会挤到「要回」竖着排）。
      // v4.65（用户 m36234）：退回纯文字时只在结论旁标「回退」，不再挂悬停说明。
      // 2026-10-31（用户 m05138）：失败只写在结论列，这一格不再塞「决策失败」徽标；
      // 「看图退回」也只在决策成功时作为补充，别把两种结果混在一行。
      var itag;
      if(icnt){
        itag = " <span class='dim'>· 图" + icnt + "</span>";
      }else{
        itag = (ifb && !r.failed) ? " <span class='tag warn'>回退</span>" : "";
      }
      // 用户 m05124 第 8 条：决策轮也要看得到防抖——「防抖 7s + 2s」。
      var del = Number(r.decision_debounce) || 0;
      var tk = r.tokens || {};
      html += "<tr class='round-row' data-round='" + esc(r.name) + "'>";
      html += "<td class='num' data-label='时间'>" + fmtTimeHtml(r.ts) + "</td>";
      html += "<td class='res' data-label='结果'>" + decisionConcl(r) + "</td>";
      html += "<td class='lft rtxt' data-label='决策理由' title='" + esc(tip) + "'><span class='ell'>" + esc(body) + "</span></td>";
      // 用户 m15537 第 4 条：渠道单独一列（在模型列左边），模型格只留模型名。
      // 用户 m02449：渠道列不换行，装不下就省略号截尾。
      // 2026-12-02（用户 m16011）：渠道列不会被截断，悬停文案与可见文字完全一样，删掉 title。
      html += "<td class='chc' data-label='渠道'>" +
              (mch ? "<span class='chw'>" + esc(mch) + "</span>" : "<span class='dim'>—</span>") + "</td>";
      html += "<td class='mdl' data-label='决策模型'>" +
              "<span class='mn'><span class='mnt'>" + esc(mlabFull) + "</span>" +
              (r.decision_via === "fallback" ? "<span class='tag pend'" +
                ">备用</span>" : "") + "</span></td>";
      // 用户 m06215：模型列后面跟一格思考等级。
      html += "<td class='eff' data-label='思考'>" + effortCellHtml(r.decision_effort) + "</td>";
      // 用户 m13212：防抖单独占一列，用时列只写判定本身，读起来就是「防抖 7s + 3s」。
      html += "<td class='num' data-label='防抖'>" + (del ? fmtDur(del) : "<span class='dim'>—</span>") + "</td>";
      html += "<td class='num' data-label='用时'>" + (el ? fmtDur(el) : "<span class='dim'>—</span>") + "</td>";
      // 看图张数跟着「窗口条数」走：那是这一轮喂进去多少内容，放结论格里会把
      // 「理由」列挤窄、整行被撑成好几行（真机截图见过）。
      // 用户 m00669（2026-12-07）：这一格算真实进入上下文的条数——窗口里的
      // bot 回复、决策注记和待发都算，只把按条注入的中期摘要排除。走势柱仍按
      // 它自己的「只数 user」口径画，两者不再强行对齐。
      var dShow = realWindowCount(r);
      // 用户 m13767：这一格里的「N 条」和标签锁在一行——以前标签会掉到第二行，看着像两行数据。
      html += "<td class='num' data-label='窗口条数'><span class='wn'>" + dShow + " 条" + itag + "</span></td>";
      html += "<td class='num tokc' data-label='token（入/出）'>" + (tk.input
        ? "<span class='tokw'>" + tokText(tk.input) + " / " + tokText(tk.output) + "</span>"
        : "<span class='dim'>—</span>") + "</td>";
      // 用户 m32260：这一格只写总体积——文字那点体积跟图片比可以忽略，合成一个数、
      // 按 MB 看更省地方；文 / 图明细与估算口径都挂在 title 上（volCellHtml）。
      html += "<td class='num vol' data-label='体积估算'>" + volCellHtml(r) + "</td>";
      var est = (r.hit_estimate === null || r.hit_estimate === undefined) ? null : Number(r.hit_estimate);
      html += "<td class='num' data-label='命中预估'>" + (est === null ? "<span class='dim'>—</span>"
        : "<span class='est'>" + est.toFixed(1) + "%</span>") + "</td>";
      var hit = (tk.cache_hit === null || tk.cache_hit === undefined) ? null : Number(tk.cache_hit);
      html += "<td class='num' data-label='缓存命中'>" +
        (hit === null ? (r.cache_unreported ? cacheUnreportedCell() : "<span class='dim'>—</span>") : hit.toFixed(1) + "%") + "</td>";
      // v4.01（用户 m11166 图3）：末列叫「触发类型」——概率类（概率 / 曲线 / 动态）
      // 写「触发概率 X %」；@、叫昵称这种没有概率的写来源，跟回复记录同一套叫法。
      var tp = Number(r.trigger_prob) || 0;
      var dsrc = String(r.decision_source || "");
      var tcell;
      if(r.smart_trim_forced){
        tcell = "强制裁切";
      } else if(tp > 0){
        // 用户 m02038 第 7 条：写成「2% 概率」。窄屏下百分号会被折到下一行，
        // 所以整段套 nowrap（以前是靠数字和 % 之间的不换行空格粘住，看着多个空格）。
        // 用户 m11430：窄屏下这格只有 58px，锁死一行会压到右边；改成宽屏锁一行、窄屏折行。
        // 用户 m02449：窄屏下「概率」二字会折到第二行。整段仍锁一行，装不下时由
        // fitCols 给表挂 .tprob-off 把「概率」藏掉，只留百分比（跟「N 步」同一套做法）。
        tcell = "<span class='tprob'>" + (Math.round(tp * 10) / 10) + "%<span class='tpw'> 概率</span></span>";
      } else if(dsrc && dsrc !== "decision"){
        tcell = esc(REASON_LABEL[dsrc] || dsrc);
      } else {
        tcell = "<span class='dim'>—</span>";
      }
      html += "<td class='lft' data-label='触发类型'>" + tcell + "</td>";
      html += "</tr>";
      html += "<tr class='round-detail' data-detail='" + esc(r.name) + "' data-cspan='14' style='display:none'><td colspan='14'><div class='hint'>加载中…</div></td></tr>";
    });
    html += "</tbody></table></div>";
    box.innerHTML = html;
    // 列名在拼 HTML 时已经写进每个 <td> 的 data-label，这里不再二次遍历。
    fitCols();
    // 展开着的那几行原样塞回去：节点是从上一版表格里捞的，内容还在，不用重新请求
    box.querySelectorAll("[data-detail]").forEach(function(row){
      var name = row.getAttribute("data-detail"), old = ctxDecisionDetails[name];
      if(!old) return;
      refreshRecordTrimStatus(old, name, true);
      row.parentNode.replaceChild(old, row);
      if(old.previousElementSibling) old.previousElementSibling.classList.toggle("open", old.style.display !== "none");
    });
  }

  // 用户 m15537 第 3 条：多步命中不再逐步铺开（一行要 300px，格子只有 130px），
  // 折成一句「3 步 42.1%」。平均值按每步的输入 token 加权——步数多的那步权重更大，
  // 比算术平均更接近整轮的真实占比；某步没有 in 时退回算术平均。
  function stepAvgPct(ss, key){
    if(!Array.isArray(ss) || !ss.length) return null;
    var sum = 0, wsum = 0, plain = 0, n = 0;
    for(var i = 0; i < ss.length; i++){
      var o = ss[i] || {};
      var v = o[key];
      if(v === null || v === undefined || v === "" || isNaN(Number(v))) continue;
      // v4.9x（用户 m02038 第 2 条）：反推出来的步带 full_est（这一步完整 prompt 的
      // token 数），按它加权才是「整轮合计」的口径；没有 full_est 的老记录仍按 in 加权。
      var w = Number(o["full_est"]) || Number(o["in"]) || 0;
      sum += Number(v) * w;
      wsum += w;
      plain += Number(v);
      n++;
    }
    if(!n) return null;
    return wsum > 0 ? (sum / wsum) : (plain / n);
  }

  // 用户 m25513：上游没回报缓存、又反推不出来时，别只画一个「—」——直接写清楚是上游没给。
  // 跟「命中预估」不同：预估是我们自己算的，这一格是上游压根没给证据。
  function cacheUnreportedCell(){
    return "<span class='dim'>上游未报</span>";
  }
  // 用户 m06215：这一轮实际带的思考等级（reasoning_effort）。设置页下拉显示的是英文原值，
  // 这里只写中文短标签。空串 = 跟随模型自己的设置（没传这个参数）；
  // null = 这条是旧记录（当时还没存这个字段），显示「—」。
  var EFFORT_LABEL = {off: "关", low: "低", medium: "中", high: "高", xhigh: "极高", max: "最高"};
  function effortCellHtml(v){
    if(v === null || v === undefined){
      return "<span class='dim'>—</span>";
    }
    var raw = String(v).trim().toLowerCase();
    if(!raw){
      return "<span class='dim'>跟随</span>";
    }
    return esc(EFFORT_LABEL[raw] || raw);
  }

  // 子代理没有显式设置思考等级时，宿主会跟随模型自身设置；不能显示成「—」，
  // 也不能硬写一个等级。记录里带了显式值才显示真实等级。
  function flowEffortHtml(f){
    var u = (f && f.usage) || {};
    var s = (f && f.subagent_flow_summary) || {};
    var v = (f && f.reasoning_effort !== null && f.reasoning_effort !== undefined) ? f.reasoning_effort
          : (f && f.effort !== null && f.effort !== undefined) ? f.effort
          : (u.reasoning_effort !== null && u.reasoning_effort !== undefined) ? u.reasoning_effort
          : (s.reasoning_effort !== null && s.reasoning_effort !== undefined) ? s.reasoning_effort
          : (s.effort !== null && s.effort !== undefined) ? s.effort : null;
    if(v === null || v === undefined || !String(v).trim()) return "<span class='dim'>默认</span>";
    return effortCellHtml(v);
  }


  function renderCtxRounds(items, preserveDetails){
    // 三页共用一个容器：隐藏时只更新数据，不绘制回复表。
    if(ctxPane !== "rounds") return;
    noteCtxPane("rounds", items);
    var box = document.getElementById("ctx-rounds");
    if(!preserveDetails) ctxRoundDetails = Object.create(null);
    else box.querySelectorAll("[data-detail]").forEach(function(row){
      ctxRoundDetails[row.getAttribute("data-detail")] = row;
    });
    var names = Object.create(null);
    items.forEach(function(r){ names[r.name] = true; });
    Object.keys(ctxRoundDetails).forEach(function(name){
      if(!names[name]) delete ctxRoundDetails[name];
    });
    // 标题和「实时窗口 / 最近请求」切换在窗口面板的标题行里，这边不再重复一遍
    box.style.display = (ctxPane === "rounds" || ctxPane === "decisions") ? "" : "none";
    var html = "";
    if(!items.length){
      box.innerHTML = "<div class='empty'>还没有请求记录</div>";
      return;
    }
    // 走势图一直铺到右边（不锁柱子），表格分页列（用户 m30613 要翻页）
    var total = items.length;
    var pages = Math.max(1, Math.ceil(total / CTX_PAGE_SIZE));
    if(ctxRoundPage > pages - 1) ctxRoundPage = pages - 1;
    if(ctxRoundPage < 0) ctxRoundPage = 0;
    var start = ctxRoundPage * CTX_PAGE_SIZE;
    var shown = items.slice(start, start + CTX_PAGE_SIZE);
    // 这一行跟「实时窗口」页的走势图标题行走同一套坐标（.trend-hd，左边 12px），
    // 以前是裸 .hint 贴左边缘，两页切来切去那行字会跳一下（用户 m30613）
    var pager = "<span class='pg'>" +
      "<button data-pg='first'" + (ctxRoundPage === 0 ? " disabled" : "") + ">«</button>" +
      "<button data-pg='prev'" + (ctxRoundPage === 0 ? " disabled" : "") + ">‹</button>" +
      "<span class='pg-i'>" + (ctxRoundPage + 1) + " / " + pages + "</span>" +
      "<button data-pg='next'" + (ctxRoundPage >= pages - 1 ? " disabled" : "") + ">›</button>" +
      "<button data-pg='last'" + (ctxRoundPage >= pages - 1 ? " disabled" : "") + ">»</button>" +
      "</span>";
    // 用户 m14026 第 2 条：标题报实际读到的条数，不再报配置里的保留上限（100）。
    html += "<div class='trend-hd' style='margin-bottom:8px'><span>最近 " + total + " 次</span>";
    html += recordPageSummary(shown);
    html += "<span class='grow'></span>" + pager + "</div>";
    html += "<div class='tbl'><table><thead><tr><th>时间</th><th>结果</th>" +
            // v4.85（用户 m10425 第 8 条）：跟决策表同一列位置放这一轮的说明——决策那边
            // 是「决策理由」，回复这边是真正发出去的正文。两张表因此都是 14 列（用户 m06215 又加了「推理强度」）。
            "<th class='lft'>回复<wbr>内容</th>" +
            // v4.84（用户 m09179 第 10 条）：回复快照也记下这一轮用的渠道与模型。
            // 用户 m00375 第 8 条：这里的「渠道」要的是 API 渠道（供应商实例名），
            // 不是 IM 平台；列名改成「回复模型」。
            "<th class='lft'>渠道</th>" +
            "<th class='lft'>回复<wbr>模型</th>" +
            "<th class='lft'>思考</th>" +
            "<th class='lft'>防抖</th>" +
            "<th class='lft'>用时</th><th class='lft'>窗口<wbr>条数</th>" +
            "<th class='lft'>token<wbr><span class='nw'>（入/出）</span></th>" +
            "<th class='lft'>体积<wbr>估算</th>" +
            "<th class='lft'>命中<wbr>预估</th>" +
            "<th class='lft'>缓存<wbr>命中</th><th class='lft'>触发<wbr>类型</th></tr></thead><tbody>";
    shown.forEach(function(r){
      // 用户 m53816：子代理流程是记录列表里独立的一条，排在派发那次调用与回传之间。
      // 模型 / token / 缓存优先取宿主子代理用量里的真实值，只有估算值才标「≈」；取不到的留「—」。
      if(String(r.kind || "") === "subagent_flow"){
        var sf = r.subagent_flow_summary || {};
        var sfRounds = Number(sf.rounds) || 0;
        var sfMsgs = Number(sf.steps) || 0;
        var sfTools = Number(sf.tool_calls) || 0;
        var sfTitle = String(sf.title || "子代理");
        var sfRes = String(sf.result || "").replace(/\s+/g, " ").trim();
        var sfErr = String(sf.error || "").trim();
        var sfEst = !!sf.usage_estimated;
        var sfModel = String(sf.model || "").trim();
        var sfProvider = String(sf.provider || "").trim();
        var sfIn = Number(sf.input_tokens) || 0;
        var sfOut = Number(sf.output_tokens) || 0;
        var sfTok = (sfIn || sfOut) ? tokText(sfIn) + " / " + tokText(sfOut) : "";
        var sfDur = fmtFlowDur(sf.elapsed_ms);
        var sfVol = fmtFlowBytes(sf.payload_bytes);
        var sfCache = (sf.cache_hit === null || sf.cache_hit === undefined) ? "" :
                      Number(sf.cache_hit).toFixed(1) + "%";
        var sfTip = sfTitle + " · " + flowStatusText(sf.status) + " · " + sfRounds + " 轮" +
                    (sfMsgs && sfMsgs !== sfRounds ? "（" + sfMsgs + " 条消息）" : "") +
                    (sfTools ? "；工具 " + sfTools + " 次" : "") +
                    (sfModel ? "；模型：" + sfModel : "") + (sfTok ? "；token：" + sfTok : "") +
                    (sfDur ? "；用时：" + sfDur : "") + (sfCache ? "；缓存：" + sfCache : "") +
                    (sfRes ? "；结果：" + sfRes : "") + (sfErr ? "；错误：" + sfErr : "") +
                    (sfEst ? "；用量按宿主子代理用量时间窗估算" : "");
        html += "<tr class='round-row flow-row' data-round='" + esc(r.name) + "'>";
        html += "<td class='num' data-label='时间'>" + fmtTimeHtml(r.ts) + "</td>";
        html += "<td class='res' data-label='结果'><span class='tag flow'>子代理</span></td>";
        html += "<td class='lft rtxt' data-label='回复内容' title='" + esc(sfTip) + "'><span class='ell'>" +
                esc(sfRes ? (sfTitle + "：" + sfRes) : sfTitle) + "</span></td>";
        html += "<td class='chc' data-label='渠道'>" +
                (sfProvider ? esc(sfProvider) : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='mdl' data-label='回复模型'>" +
                (sfModel ? "<span class='mn'><span class='mnt'>" + (sfEst ? "≈" : "") + esc(sfModel) + "</span></span>"
                         : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='eff' data-label='思考'>" + flowEffortHtml(r) + "</td>";
        html += "<td class='num' data-label='防抖'><span class='dim'>—</span></td>";
        html += "<td class='num' data-label='用时'>" + (sfDur ? sfDur : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='num' data-label='窗口条数'>" + (sfRounds ? sfRounds + " 轮" : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='num tokc' data-label='token（入/出）'>" +
                (sfTok ? (sfEst ? "≈" : "") + sfTok : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='num vol' data-label='体积估算'>" + (sfVol ? sfVol : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='num' data-label='命中预估'><span class='dim'>—</span></td>";
        html += "<td class='num' data-label='缓存命中'>" +
                (sfCache ? (sfEst ? "≈" : "") + sfCache : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='lft' data-label='触发类型'>子代理</td></tr>";
        html += "<tr class='round-detail' data-detail='" + esc(r.name) + "' data-cspan='14' style='display:none'><td colspan='14'><div class='hint'>加载中…</div></td></tr>";
        return;
      }
      var tk = r.tokens || {};
      html += "<tr class='round-row' data-round='" + esc(r.name) + "'>";
      // v4.78（用户 2026-11-07 第 5 条）：回复记录不再显示快照编号。编号是「实时窗口快照」
      // 的标识（v4.71 用户 m01516 第 3 条），回复快照是另一种东西，不该共用一套号。
      html += "<td class='num' data-label='时间'>" + fmtTimeHtml(r.ts) + "</td>";
      html += "<td class='res' data-label='结果'>" + roundResultHtml(r) + "</td>";
      // v4.85（用户 m10425 第 8 条）：这一轮真正发出去的正文。跟决策表的理由列一样只露
      // 前面一段，完整正文挂在 title 上；老快照没有 reply_text，显示「—」。
      // 用户 m17383 图5：失败时回复内容列改为失败原因，完整原因（和已有正文）留在 title。
      var failWhy = failReasonText(r);
      var rtxtFull = String(r.reply_text || "").replace(/\s+/g, " ").trim();
      var rtxt = failWhy || rtxtFull;
      if(!rtxt){
        html += "<td data-label='回复内容'><span class='dim'>—</span></td>";
      }else{
        // 用户 m13442 图1：正文一长就换行，把整行撑高。改成单行省略，完整正文留在 title 里。
        var rtip = failWhy ? (failWhy + (rtxtFull ? "；回复内容：" + rtxtFull : "")) : rtxt;
        html += "<td class='lft rtxt' data-label='回复内容' title='" + esc(rtip) + "'><span class='ell'>" + esc(rtxt) + "</span></td>";
      }
      // v4.84（用户 m09179 第 10 条）：回复快照也记下这一轮用的渠道与模型。
      // v4.84 之前写的快照没有这两个键，显示「—」，别当成「没用到模型」。
      // 用户 m00375 第 8 条：这一格要的是 API 渠道（供应商实例名）+ 模型名。
      // 以前写的是 IM 平台（QQ / webchat），用户说那不是他要的渠道。
      // reply_provider 是这次新加的键，老快照没有就只显示模型名；
      var rpv = String(r.reply_provider || "").trim();
      var rch = String(r.reply_channel || "").trim();
      var rmd = String(r.reply_model || "").trim();
      // 用户 m15537 第 4 条：渠道单独一列（在模型列左边），模型格只留模型名。
      if(!rpv && !rmd){
        html += "<td class='chc' data-label='渠道'><span class='dim'>—</span></td>";
        html += "<td class='mdl' data-label='回复模型'><span class='dim'>—</span></td>";
      }else{
        html += "<td class='chc' data-label='渠道'>" + (rpv ? "<span class='chw'>" + esc(rpv) + "</span>" : "<span class='dim'>—</span>") + "</td>";
        html += "<td class='mdl' data-label='回复模型'>" +
                 "<span class='mn'><span class='mnt'>" + esc(rmd || "—") + "</span></span></td>";
      }
      // 用户 m06215：模型列后面跟一格思考等级。
      html += "<td class='eff' data-label='思考'>" + effortCellHtml(r.reply_effort) + "</td>";
      // 用时（用户 m10749 第 7 条）：改成「流水线总耗时」——跟 ④ 明细里那条同口径，
      // 从请求开始到请求结束（模型思考 + 工具调用都算在内），不含回复慢慢吐字那段。
      // 原来用的是 elapsed_trigger（触发 → 请求结束），把前面的防抖等待也算了进去，
      // 于是常看到「API 才 5 秒、这里十几秒」。
      // 用户 m05453：抖动 → 决策 → 回复是三段。这一段只写回复本身（请求开始到结束），
      // 抖动与决策各自单独写，别再把它们混成「防抖 12 秒」。
      var dur = (r.elapsed != null) ? r.elapsed : null;
      // 用户 m06046 图4：回复这一行不再显示防抖。进阶模式下抖动那几秒是「决策之前」
      // 的等待，已经记在决策那一行；这里再取一次算出的是 started - 触发时刻，
      // 把决策耗时也裹了进去，数是错的。回复行只留 决策 / 发送 / 流水线。
      var dbt = 0;
      // 用户 m14406 第 1、2 条：这一格不再挂悬停说明。以前 title 写「中间决策判定用了 2.3s」，
      // 读起来像把决策也算进了这一格；它其实只是回复自己的流水线（请求开始 → 请求结束）。
      // 用户 m05124 第 8 条 / m05453：三段摆进格子里——「决策 5s + 发送 3s + 流水线 12s」。
      // 用户 m06046 图4：回复行不再算防抖（抖动发生在决策之前，算在这里会把决策耗时裹进去）。
      // 用户 m07562 图2：这一格只写「流水线总耗时」，不再拆成
      // 「决策 2.3s + 发送 3.2s + 6.4s」——三个数并排看着像三段不同的耗时，
      // 反而看不出这一轮总共花了多久。
      var durCell;
      if(dur == null && r.elapsed_trigger == null){
        durCell = "<span class='dim'>—</span>";
      } else {
        durCell = (dur != null) ? fmtDur(dur) : fmtDur(r.elapsed_trigger);
      }
      // 用户 m13212：防抖不再并进「流水线」，单独一列——读起来是「防抖 7s + 11s」。
      // 用户 m06046 当年嫌算错的是「把决策耗时也算进回复行」，所以这里只取纯抖动那段：
      // 引擎量到的 debounce_fixed 优先，没有再退回 debounce - 决策耗时。
      var dbo = Number(r.elapsed_debounce) || 0;
      html += "<td class='num' data-label='防抖'>" + (dbo > 0 ? fmtDur(dbo) : "<span class='dim'>—</span>") + "</td>";
      html += "<td class='num' data-label='用时'>" + durCell + "</td>";
      // 用户 m02038 第 4 条：这一格只写「上下文窗口里总共有多少条」+「请求里实际带了多少张图」。
      // 待发不再单独标出来——它还没并进窗口，混进条数里会让人以为窗口有 50 多条。
      // 用户 m00669（2026-12-07）：同决策表，窗口条数算真实上下文，只排除摘要。
      var wShow = realWindowCount(r);
      var wHas = (typeof r.window_total === "number") || (typeof r.window_counted === "number")
        || (typeof r.window_user === "number") || wShow > 0;
      // 图片：请求里实际带了多少张（含转发实际暴露的、历史里的、待发的），不是窗口里出现过多少张。
      var rimg = Number(r.image_count) || 0;
      var rimgB = Number(r.image_base64_estimated_bytes) || 0;
      var rimgTag = rimg
        ? " <span class='dim'>· 图" + rimg + "</span>"
        : "";
      html += "<td class='num' data-label='窗口条数'>" + (wHas ? wShow + " 条"
                                     : "<span class='dim'>—</span>") +
                rimgTag + "</td>";
      // 字符数 / 字符每 token / 文本体积各占一列：原来三条全挤在 token 单元格
      // 底下那一行小字里，右边空出一大片，也没法按列比较（用户 m33271 图1）
      // v3.58（用户 m16875 图4）：token 是整轮各步之和。多步（有工具调用）时第二步会把前面的
      // 上下文再发一遍，同一个字符数能算出完全不同的 token，所以这里把步数写在格子里，
      // 比率一律按「首步 input」算——那才是这一份上下文真正花掉的 token。
      var stN = Number(r.steps) || 0;
      html += "<td class='num tokc' data-label='token（入/出）'>" + (tk.input
        ? "<span class='tokw'>" + tokText(tk.input) + " / " + tokText(tk.output) +
          (stN > 1 ? "<span class='stp'>" + stN + " 步</span>" : "") + "</span>"
        : "<span class='dim'>—</span>") + "</td>";
      // v3.63（用户 m18492）：整列「字符」删掉——跟 token 不可比，看分段字数的去请求详情。
      // v3.62（用户 m18059 第 1 条）：字符/token 整列删掉——多步轮的 token 是各步合计、字符只算一次，
      // 这个比率在多步轮上本来就没有可比性，标「1步」也还是容易被读成一整轮的数。
      // 用户 m32260：跟决策表同口径——格子里只写总体积，文 / 图明细挂在 title 上。
      html += "<td class='num vol' data-label='体积估算'>" + volCellHtml(r) + "</td>";
      // 命中预估（用户 m41511）：后端按「本轮公共前缀占比」算基准，只在距上一轮
      // 超过 3 小时时打五折（离线 97 轮 MAE 10.1pp）；不再写「（字符）」也不再拿上一轮实测去平均。
      var est = (r.hit_estimate === null || r.hit_estimate === undefined) ? null : r.hit_estimate;
      // v3.22 第 5 条：公式没动（117 轮离线比过约 20 套，字符前缀比例已经最准），
      // 改由后端给一句话说明这一轮为什么低/高：窗口裁切/重建、间隔过期、与实测差多少。
      // v3.24（用户 m45932 第1条）：这一格连悬停注释都不要了 —— 断因那句也不挂，
      // 想要原因去看右侧「缓存命中」列的实际值和对面的窗口走势。
      // v3.62（用户 m18059 第 1 条）：多步轮也要逐步写。第 1 步用后端的老口径（首步文本与上一轮同位置的
      // 公共前缀）；第 2 步起的 prompt 前缀就是上一步的整段输入，所以逐步预估 = 上一步 in ÷ 这一步 in。
      // 用户 m15537：中转站只报「没命中那截」时这一步的 in 会比上一步还小，前缀模型不成立，
      // 后端给 null，这里写「—」不计入平均，免得算出 845.6% 这种数。
      var ss = Array.isArray(r.step_stats) ? r.step_stats : null;
      var estCell;
      if(stN > 1 && ss && ss.length > 1){
        // 用户 m15537 第 3 条：逐步铺开一行要 300px，格子只有 130px，折成三行还把整行拉高。
        // 折成一句「3 步 42.1%」，按每步输入 token 加权平均。
        var eAvg = stepAvgPct(ss, "est");
        if(eAvg === null && est != null) eAvg = Number(est);
        if(eAvg === null){
          estCell = "<span class='dim'>—</span>";
        }else{
          estCell = "<span class='steps'><span class='stp'>" + ss.length + " 步 </span><span class='est'>" + eAvg.toFixed(1) + "%</span></span>";
        }
      } else {
        estCell = (est == null) ? "<span class='dim'>—</span>"
          : "<span class='est'>" + Number(est).toFixed(1) + "%</span>";
      }
      html += "<td class='num' data-label='命中预估'>" + estCell + "</td>";
      // v3.59（用户 m17212 第 1 条）：实测量的是整轮各步合计（第二步会把前面整段再发一遍，
      // 所以天然偏高）；多步轮把首步命中一起写出来，跟上面的预估才是同一个量。
      var fch = (r.first_cache_hit === null || r.first_cache_hit === undefined) ? null : Number(r.first_cache_hit);
      // v3.60（用户 m17581 第 4 条）：多步轮按步写「1步 55.2% · 2步 89.5%」——每一步都是该步 cached ÷ 该步 input，
      // 第二步把前文再发一遍天然就高，混成一个整轮数看不出口径。后端没带 step_stats 的老记录退回「整轮 X%（首步 Y%）」。
      var cacheCell = "";
      // 用户 m05873：上游没回报 cached_tokens 时，这一格统一写「上游未报」，不再显示反推值。
      // 反推是「本地估算的完整 prompt − 上游上报」，而本地估算偏高（文本按 0.8333 token/字，
      // 实测约 0.58；图片按 1032/张，实测有的轮只有 50–180/张），分母虚高就会凭空算出
      // 30% 左右的假命中，跟上游面板只有真命中那几行才有徽标对不上。
      if(r.hit_inferred || r.cache_unreported){
        cacheCell = cacheUnreportedCell();
      } else if(tk.cache_hit === null || tk.cache_hit === undefined){
        cacheCell = "<span class='dim'>—</span>";
      } else if(stN > 1 && ss && ss.length > 1){
        var nAvg = stepAvgPct(ss, "hit");
        if(nAvg === null){
          cacheCell = tk.cache_hit + "%";
        }else{
          cacheCell = "<span class='steps'><span class='stp'>" + ss.length + " 步 </span>" + nAvg.toFixed(1) + "%</span>";
        }
      } else {
        cacheCell = tk.cache_hit + "%" + ((stN > 1 && fch !== null) ? " <span class='dim'>（首步 " + fch + "%）</span>" : "");
      }
      html += "<td class='num' data-label='缓存命中'>" + cacheCell + "</td>";
      // 用户 m16808：回复记录的触发列只写大类，不再带「静默冒泡」「曲线触发 · 18% · 连 N 条」这些细项。
      // 判定顺序：重试轮 → 重试触发；决策通过/决策轮 → 决策触发；静默 → 静默触发；裁切快照保留窗口裁切。
      var rlab;
      if(r.retry_of){
        rlab = "重试触发";
      } else if(r.decision_passed || r.decision_only || r.trigger_reason === "decision"){
        rlab = "决策触发";
      } else if(r.trigger_reason === "silent"){
        rlab = "静默触发";
      } else if(r.trim_only || r.trigger_reason === "trim"){
        rlab = "窗口裁切";
      } else {
        rlab = esc(REASON_LABEL[r.trigger_reason] || r.trigger_reason || "-");
      }
      // v3.90（用户 m05623 第 1 条）：裁切快照在「触发」列挂「待发 N」——那次裁切里
      // 有几条是攒着还没发出去的；以前只有把鼠标停在「窗口条数」上才看得到这个数。
      var trimPendN = Number(r.trim_pending_count) || 0;
      if(trimPendN > 0 && (r.trim_only || r.trigger_reason === "trim")){
        rlab += " <span class='tag pend'>待发 " + trimPendN + "</span>";
      }
      html += "<td data-label='触发类型'>" + rlab + "</td></tr>";
      // v3.94：cspan 是详情加载器里的局部变量（renderCtxRounds 里取不到），
      // 这里直接写死并带上 data-cspan，展开时才不会被加载器按 9 列重排。
      // v4.84 加「渠道 / 模型」、v4.85 加「回复内容」、v4.88 把渠道拆成独立列，
      // 用户 m06215 又加了「推理强度」，回复表现在 14 列。
      html += "<tr class='round-detail' data-detail='" + esc(r.name) + "' data-cspan='14' style='display:none'><td colspan='14'><div class='hint'>加载中…</div></td></tr>";
    });
    html += "</tbody></table></div>";
    box.innerHTML = html;
    // 列名在拼 HTML 时已经写进每个 <td> 的 data-label，这里不再二次遍历。
    fitCols();
    box.querySelectorAll("[data-detail]").forEach(function(row){
      var name = row.getAttribute("data-detail"), old = ctxRoundDetails[name];
      if(!old) return;
      refreshRecordTrimStatus(old, name, false);
      row.parentNode.replaceChild(old, row);
      if(old.previousElementSibling) old.previousElementSibling.classList.toggle("open", old.style.display !== "none");
    });
    prefetchRecentSnaps();
  }

  // 请求索引也要轮询；未变化不碰 DOM，变化时复用详情节点，保留内部展开与媒体状态。
  var ctxRoundsLoads = Object.create(null);
  // 用户 m13250 第 2 条：后端「保留请求数」原样带回来，请求页标题跟着它走
  var ctxKeep = 0;
  var ctxWindowRequest = 0;
  var ctxWindowInFlight = null;
  function invalidateCtxRequests(){
    ++ctxWindowRequest;
    ctxRoundsLoads = Object.create(null);
    ctxWindowInFlight = null;
    ++ctxDecisionsRequest;   // v3.91（用户 m05749）：决策记录跟着会话换代
    ctxDecisions = [];
    ctxDecisionsSid = "";
    ctxDecisionsAt = 0;
    ctxDecisionsError = "";
    ctxDecTrend = [];
    ctxDecFolded = 0;
    ctxTrendReq = false; ctxTrendDec = false;   // v4.83：换代后重新等两路趋势
    ctxSnapKeep = 0;
    ctxSnapTotal = 0;
    ctxDecisionsInFlight = null;
    ctxDecisionsInFlightSid = "";
    ctxDecPrefetched = "";
    roundRecCache = Object.create(null);
    resetCtxPaneCache();
    pollRoundSig = Object.create(null);
    ctxRoundsFull = false;
  }
  function fmtBytes(n){
    if(n === null || n === undefined || !n) return "—";
    if(n < 1024) return n + " B";
    // 用户 m11361：100 KB 起直接用 MB，少一位数字，体积估算那格才排得下一行。
    if(n < 102400) return (n / 1024).toFixed(1) + " KB";
    return (n / 1048576).toFixed(2) + " MB";
  }
  // 用户 m32260：体积估算格只写一个总数——文字那点体积跟图片比可以忽略，
  // 合成一个数按 MB 看更省地方；文 / 图明细、图片张数、是否估算都保留在 title。
  function volCellHtml(r){
    var pi = payloadInfo(r);
    if(!pi.known && !pi.total) return "<span class='dim'>—</span>";
    return "<span class='volv' title='" + esc(pi.note) + "'>" +
      (pi.partial ? "≥ " : "") + fmtBytes(pi.total) + "</span>";
  }

  // 时长（秒）→ 人看的短格式：运行状态、消息间隔、请求表「用时」列都用它（v3.19 统一）
  function fmtDur(s){
    if(s === null || s === undefined) return "—";
    s = Math.max(0, s);
    if(s < 1) return Math.max(1, Math.round(s * 1000)) + "ms";
    // 整数秒不补 .0（「5s前收到消息」比「5.0s前」自然），亚秒级才留一位
    if(s < 60) return (s < 10 ? s.toFixed(1).replace(/\.0$/, "") : String(Math.round(s))) + "s";
    var m = Math.floor(s / 60), r = Math.round(s % 60);
    if(m < 60) return m + "m" + (r ? r + "s" : "");
    // 跨小时的间隔（「距上一轮」常见）用 h/d，240m 不如 4h 直观
    var h = Math.floor(m / 60), rm = m % 60;
    if(h < 24) return h + "h" + (rm ? rm + "m" : "");
    var d = Math.floor(h / 24), rh = h % 24;
    return d + "d" + (rh ? rh + "h" : "");
  }

  // v4.68（用户 m02472）：24 小时 token 会到百万级，原来一律折成 k（2119831 → 2119.8k），
  // 位数太多反而看不清量级。现在 k / M / B 三档往上走。
  function tokText(n){
    if(n === null || n === undefined) return "—";
    if(n >= 1e9) return (n / 1e9).toFixed(1) + "B";
    if(n >= 1e6) return (n / 1e6).toFixed(1) + "M";
    return n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n);
  }


  // 记录页 ①–⑥ 的标题和副标题只在这里生成，三档与决策/回复两页共用。
  // 工具定义常驻第一行，之后系统提示词 → 历史 → 本轮 → 注入 → 轨迹顺延编号；
  // 裁切快照只有历史这一段，此时从 ① 起连续编号，不跳号。
  var RECORD_SEQ_LABELS = {tool:"工具定义", sys:"系统提示词", hist:"历史消息", cur:"本轮消息", inj:"注入部分", trace:"agent 轨迹"};
  var RECORD_SEQ_NUMS = ["①", "②", "③", "④", "⑤", "⑥"];
  function recordSeqTitle(key, hasTools, trimOnly){
    var order = trimOnly ? ["hist"] : (hasTools ? ["tool","sys","hist","cur","inj","trace"] : ["sys","hist","cur","inj","trace"]);
    var i = order.indexOf(key);
    return i < 0 ? RECORD_SEQ_LABELS[key] : (RECORD_SEQ_NUMS[i] + " " + RECORD_SEQ_LABELS[key]);
  }
  var RECORD_NO_TRACE_HTML = "<div class='tail-note'>这一轮没有轨迹记录。</div>";

  function recordOriginHint(actualRaw){
    if(!actualRaw) return "本地快照投影";
    return actualRaw.boundUnknown ? "历史分界未保存，列出完整组装内容" : "实际发送 · 组装消息原文";
  }
 function recordSeqSystemSub(chars, names){
    return "· " + chars + " 字符 · 固定内容";
 }
  function recordSeqHistorySub(count, chars, preLen, hits, miss, source){
    var s = "· " + count + " 条 · " + chars + " 字符";
    if(preLen >= 0) s += " · 本地前缀复用 " + hits + " 条 · 非前缀 " + miss + " 条" +
      (source === "legacy_record_estimate" ? "；旧记录估算，非缓存实测" : "；非缓存实测");
    else if(source === "unknown") s += " · 本地前缀未知";
    return s;
  }
  function recordSeqCurrentSub(count, chars, hint){
    return "· " + count + " 条 · " + chars + " 字符 · " + hint;
  }
 function recordSeqInjectionSub(segs, chars){
    return "· " + segs + " 段 · " + chars + " 字符 · 插件注入与宿主动态段";
 }

  // Detect old decision traces that copied total elapsed onto every step.
  function isLegacyDupDecisionElapsed(tr){
    return !!(tr && tr.kind === "decision" && Number(tr.elapsed) > 0
      && Array.isArray(tr.steps) && tr.steps.length > 1
      && tr.steps.every(function(s){ return Number(s && s.time_consumed) === Number(tr.elapsed); }));
  }

  // 三档共用折叠头，单步也显示真实 token 与命中统计。
  function traceChips(tr, unreported){
    if(!tr || !(tr.steps || []).length) return "";
    var tot = tr.totals || {}, steps = tr.steps || [];
    var h = "<span class='tk'>" + steps.length + " 步</span>" +
      "<span class='tk'>工具 " + ((tr.tools || []).length) + " 次</span>" +
      "<span class='tk'>流水线总耗时 " + (tr.elapsed || 0) + " 秒</span>";
    var calls = steps.map(function(s){ return s.time_consumed; });
    if(isLegacyDupDecisionElapsed(tr)){
      h += "<span class='tk'>模型调用 " + Number(Number(tr.elapsed).toFixed(3)) + " 秒</span>";
    } else if(calls.length && calls.every(function(n){ return n !== null && n !== undefined && isFinite(Number(n)); })){
      var modelSeconds = calls.reduce(function(n, x){ return n + Number(x); }, 0);
      h += "<span class='tk'>模型调用 " + Number(modelSeconds.toFixed(3)) + " 秒</span>";
    }
    h += "<span class='tk'>输入 " + tokText(tot.input_tokens) + " · 输出 " + tokText(tot.output_tokens) + "</span>";
    // 旧记录里 cache_hit 可能缺字段，但上游已经回报了 cached_tokens；按同一口径补齐，
    // 0 也不能悄悄消失。
    var hitPct = tot.cache_hit;
    if((hitPct === null || hitPct === undefined) && tot.cached_tokens !== null && tot.cached_tokens !== undefined
       && Number(tot.input_tokens) > 0){
      hitPct = Number((Number(tot.cached_tokens) * 100 / Number(tot.input_tokens)).toFixed(1));
    }
    if(unreported) h += "<span class='tk'>缓存命中 上游未报</span>";
    else if(hitPct !== null && hitPct !== undefined) h += "<span class='tk'>缓存命中 " + hitPct + "%</span>";
    return h;
  }

  // v4.88（用户 m12096 图3 / 图4）：④ 的「调用工具」和「工具返回」以前直接复用 ①②③ 的
  // 单行 tcall 与 toolBodyHtml —— 轨迹里既没有卡头，也看不出一次调了几个工具、返回是什么类型。
  // 这里给轨迹单独一套卡：调用卡按参数键值排，返回卡带工具名 / 字数 / 类型徽标，
  // JSON 走自己的缩进树（lib-3 的 segjson 不动），文本按行、超长折叠，空结果写「（空）」。
  // 共享的 toolCallList / toolBodyHtml 一个字都不改，①②③ 继续用它们。
  var TCALL_ARG_MAX = 120;   // 参数值超过这个字数就折进 details
  var TRES_TEXT_MAX = 200;   // 文本返回超过这个字数就折进 details
  var TRES_RULE_RE = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/;

  // 参数值可能是字符串、数字、对象、数组：字符串原样，其余 JSON 化，认不出就 String()
  function traceArgText(v){
    if(v === null || v === undefined) return "";
    if(typeof v === "string") return v;
    try { return JSON.stringify(v); } catch(e){ return String(v); }
  }

  // ---- v20 G3：spawn_agent 派发卡 / 委派回执卡 ----
  var SPAWN_STATUS = {
    queued:{label:"已排队", cls:"queued"}, pending:{label:"已排队", cls:"queued"},
    running:{label:"运行中", cls:"running"},
    completed:{label:"已完成", cls:"done"}, done:{label:"已完成", cls:"done"},
    error:{label:"失败", cls:"error"}, failed:{label:"失败", cls:"error"},
    stopped:{label:"已停止", cls:"stopped"}, interrupted:{label:"已中断", cls:"stopped"},
    cancelled:{label:"已取消", cls:"stopped"}, canceled:{label:"已取消", cls:"stopped"}
  };
  function spawnStatusInfo(status){
    var key = String(status == null ? "" : status).trim().toLowerCase();
    var hit = SPAWN_STATUS[key];
    return hit ? {label:hit.label, cls:hit.cls} : {label:key || "未知状态", cls:"unknown"};
  }
  function spawnParseReceipt(raw){
    var s = String(raw == null ? "" : raw).trim();
    if(!s) return null;
    var obj = null;
    if(s.charAt(0) === "{"){ try{ obj = JSON.parse(s); }catch(e){} }
    if(!obj){
      var a = s.indexOf("{"), b = s.lastIndexOf("}");
      if(a >= 0 && b > a){ try{ obj = JSON.parse(s.slice(a, b + 1)); }catch(e){} }
    }
    if(!obj){
      obj = {}; var any = false;
      s.split(/\r?\n/).forEach(function(line){
        var m = /^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*(.*?)\s*$/.exec(line);
        if(m){ obj[m[1]] = m[2]; any = true; }
      });
      if(!any) obj = null;
    }
    if(!obj || typeof obj !== "object" || Array.isArray(obj)) return null;
    var keys = ["id","sid","kind","parent_id","title","permission_sid","status","step_index","turn"];
    for(var i = 0; i < keys.length; i++){
      if(Object.prototype.hasOwnProperty.call(obj, keys[i])) return obj;
    }
    return null;
  }
  function spawnTaskBlock(task){
    var body = String(task == null ? "" : task);
    if(!body.trim()) return "";
    var long = body.length > 160 || body.split(/\r?\n/).length > 3;
    if(long){
      return "<details class='spawn-task-fold'><summary>任务内容 · " + body.length + " 字</summary>" +
             "<div class='spawn-task'>" + esc(body) + "</div></details>";
    }
    return "<div class='spawn-task'><span class='spawn-task-k'>任务</span><span class='spawn-task-v'>" +
           esc(body) + "</span></div>";
  }
  function spawnCallCardHtml(c){
    c = c || {};
    var a = toolArgsOf(c) || {};
    var task = a.task != null ? String(a.task) : "";
    var name = String(a.name != null ? a.name : "").trim();
    var preset = String(a.preset_name || c.preset_name || "").trim();
    var cid = String(c.id || "").trim();
    var h = "<div class='tcall-card spawn-card spawn-call'><div class='spawn-hd'>" +
            "<span class='spawn-badge'>派发子代理</span>" +
            "<span class='tcall-name'>spawn_agent</span>" +
            (name ? "<span class='spawn-title'>" + esc(name) + "</span>" : "") +
            (preset ? "<span class='spawn-preset'>" + esc(preset) + "</span>" : "") +
            (cid ? "<span class='spawn-id dim'>" + esc(cid) + "</span>" : "") +
            "</div>";
    if(task.trim()) h += spawnTaskBlock(task);
    else if(!a || !Object.keys(a).length) h += "<div class='spawn-task'><span class='spawn-task-v'>" +
      esc(traceArgText(c.args) || "（无参数）") + "</span></div>";
    var extra = [];
    Object.keys(a).forEach(function(k){
      if(k === "task" || k === "name" || k === "preset_name") return;
      extra.push([k, traceArgText(a[k])]);
    });
    if(extra.length){
      h += "<details class='spawn-extra'><summary>其余参数</summary><div class='spawn-kv'>" +
        extra.map(function(kv){ return "<div class='spawn-kv-row'><span class='k'>" + esc(kv[0]) +
          "</span><span class='v'>" + esc(kv[1]) + "</span></div>"; }).join("") + "</div></details>";
    }
    return h + "</div>";
  }
  function spawnReceiptHtml(raw, opts){
    opts = opts || {};
    var obj = spawnParseReceipt(raw);
    if(!obj) return "";
    var st = spawnStatusInfo(obj.status);
    var title = String(obj.title == null ? "" : obj.title).trim();
    var id = String(obj.id == null ? "" : obj.id).trim();
    var shortId = id.length > 20 ? "…" + id.slice(-12) : id;
    var h = "<div class='spawn-card spawn-res'><div class='spawn-hd'>" +
      "<span class='spawn-badge'>子代理回执</span>" +
      "<span class='tcall-name'>spawn_agent</span>" +
      "<span class='spawn-status " + st.cls + "'>" + esc(st.label) + "</span>" +
      (title ? "<span class='spawn-title'>" + esc(title) + "</span>" : "") +
      (id ? "<span class='spawn-id dim' title='" + esc(id) + "'>" + esc(shortId) + "</span>" : "") +
      (opts.chars ? "<span class='tres-chars'>" + opts.chars + " 字</span>" : "") +
      "</div>";
    if(obj.error) h += "<div class='spawn-error'>" + esc(String(obj.error)) + "</div>";
    var shown = {id:1,sid:1,kind:1,parent_id:1,title:1,permission_sid:1,status:1,step_index:1,turn:1};
    var rows = [];
    Object.keys(obj).forEach(function(k){
      if(shown[k]) return;
      var v = obj[k];
      if(v === null || v === undefined || v === "") return;
      var txt = typeof v === "object" ? traceArgText(v) : String(v);
      if(!txt) return;
      rows.push([k, txt]);
    });
    if(opts.tool_call_id) rows.unshift(["tool_call_id", String(opts.tool_call_id)]);
    if(rows.length){
      h += "<details class='spawn-detail'><summary>查看详情</summary><div class='spawn-kv'>" +
        rows.map(function(kv){
          return "<div class='spawn-kv-row'><span class='k'>" + esc(kv[0]) + "</span>" +
                 "<span class='v'>" + esc(kv[1]) + "</span></div>";
        }).join("") + "</div></details>";
    }
    return h + "</div>";
  }

  // 一次调用一张卡：卡头工具名 + 参数个数，正文一行一个参数（.k 键 / .v 值）
  function traceCallHtml(calls){
    if(!calls || !calls.length) return "";
    calls = tcOf({tool_calls:calls});
    var h = "<div class='tcall-cards'>";
    for(var i = 0; i < calls.length; i++){
      var c = calls[i] || {};
      var name = String(c.name || "").trim() || "工具";
      var a = toolArgsOf(c), keys = a ? Object.keys(a) : [];
      if(name === "spawn_agent"){
        h += spawnCallCardHtml(c);
        continue;
      }
      h += "<div class='tcall-card'>" +
           "<div class='tcall-hd'><span class='tcall-name'>" + esc(name) + "</span>" +
           (c.id ? "<span class='dim'>" + esc(c.id) + "</span>" : "") + rawNoteHtml(c) +
           "<span class='tcall-n'>" + (keys.length ? keys.length + " 个参数" : "无参数") + "</span></div>" +
           "<div class='tcall-args'>";
      if(keys.length){
        for(var j = 0; j < keys.length; j++){
          var k = keys[j], txt = traceArgText(a[k]);
          // 值里的换行/连续空格压成单个空格，一行放得下；全文留在 details 里
          var one = txt.replace(/\s+/g, " ").trim();
          h += "<div class='tcall-arg'><span class='k'>" + esc(k) + "</span>" +
               "<span class='v'>" + esc(one.length > TCALL_ARG_MAX ? one.slice(0, TCALL_ARG_MAX) + "…" : one) + "</span>";
          if(one.length > TCALL_ARG_MAX){
            h += "<details class='tcall-more'><summary>展开全文（" + one.length + " 字）</summary>" +
                 "<div class='tcall-vfull'>" + esc(txt) + "</div></details>";
          }
          h += "</div>";
        }
      } else {
        // 参数不是对象（有的工具直接塞一段字符串），认不出就原文，别硬拆
        var raw = traceArgText(c.args);
        h += "<div class='tcall-raw'>" + esc(raw.trim() || "（无参数）") + "</div>";
      }
      h += "</div></div>";
    }
    return h + "</div>";
  }

  // 轨迹里的 JSON 缩进树：一行一个键，靠 padding-left 分层（跟 ③ 的 segjson 同一种读法，
  // 但这里是独立实现，lib-3 那份不动）。key 为 null 表示根节点。
  function traceJsonTree(v, ind, key){
    ind = ind || 0;
    var pad = "padding-left:" + (ind * 14) + "px";
    var k = (key === null || key === undefined) ? "" :
            "<span class='tj-k'>" + esc(String(key)) + "</span><span class='tj-p'>: </span>";
    var row = function(inner){ return "<div class='tj-row' style='" + pad + "'>" + k + inner + "</div>"; };
    if(v === null) return row("<span class='tj-b'>null</span>");
    if(typeof v === "boolean") return row("<span class='tj-b'>" + (v ? "true" : "false") + "</span>");
    if(typeof v === "number") return row("<span class='tj-n'>" + v + "</span>");
    if(typeof v === "string"){
      var s = v;
      if(s.length > 300) s = s.slice(0, 300) + "…（共 " + v.length + " 字）";
      return row("<span class='tj-s'>" + esc(JSON.stringify(s)) + "</span>");
    }
    if(Array.isArray(v)){
      if(!v.length) return row("<span class='tj-b'>[]</span>");
      if(ind > 8) return row("<span class='tj-b'>[…" + v.length + " 项]</span>");
      var ha = row("<span class='tj-b'>[</span><span class='tj-c'>" + v.length + " 项</span>");
      for(var i = 0; i < v.length; i++) ha += traceJsonTree(v[i], ind + 1, i);
      return ha + "<div class='tj-row' style='" + pad + "'><span class='tj-b'>]</span></div>";
    }
    if(typeof v === "object"){
      var ks = Object.keys(v);
      if(!ks.length) return row("<span class='tj-b'>{}</span>");
      if(ind > 8) return row("<span class='tj-b'>{…" + ks.length + " 个键}</span>");
      var ho = row("<span class='tj-b'>{</span><span class='tj-c'>" + ks.length + " 个键</span>");
      for(var m = 0; m < ks.length; m++) ho += traceJsonTree(v[ks[m]], ind + 1, ks[m]);
      return ho + "<div class='tj-row' style='" + pad + "'><span class='tj-b'>}</span></div>";
    }
    return row(esc(String(v)));
  }

  // 工具返回的文本美化：只整理显示，不改原文；认不出的行保持原样。
  function traceInlineHtml(s){
    var t = esc(String(s == null ? "" : s));
    t = t.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
    t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
    return t;
  }
  function tracePrettyHead(level, text){
    var lv = Math.min(3, Math.max(1, Number(level) || 3));
    return "<div class='tres-ph lv" + lv + "'>" + traceInlineHtml(text) + "</div>";
  }
  function tracePrettyPreview(raw){
    var out = [];
    String(raw == null ? "" : raw).split(/\r?\n/).forEach(function(line){
      var s = line.trim();
      if(!s || TRES_RULE_RE.test(s)) return;
      s = s.replace(/^[-*]\s+/, "").replace(/^#{1,6}\s+/, "");
      s = s.replace(/\*\*([^*]+)\*\*/g, "$1").replace(/`([^`]+)`/g, "$1");
      out.push(s);
    });
    return out.join("\n");
  }
  function tracePrettyLines(raw){
    var out = [];
    String(raw == null ? "" : raw).split(/\r?\n/).forEach(function(line){
      var s = line.replace(/\s+$/, "");
      if(!s.trim() || TRES_RULE_RE.test(s)) return;
      var m = s.match(/^[-*]\s+(#{1,6})\s+(.+)$/);
      if(m){ out.push(tracePrettyHead(m[1].length, m[2])); return; }
      m = s.match(/^\s*(#{1,6})\s+(.+)$/);
      if(m){ out.push(tracePrettyHead(m[1].length, m[2])); return; }
      m = s.match(/^[-*]\s+(.+)$/);
      if(m){ out.push("<div class='tres-li'>" + traceInlineHtml(m[1]) + "</div>"); return; }
      m = s.match(/^>\s?(.*)$/);
      if(m){ out.push("<div class='tres-quote'>" + traceInlineHtml(m[1]) + "</div>"); return; }
      m = s.match(/^([^\s:：]{1,24})\s*[:：]\s*(.+)$/);
      if(m && !/^[a-z][a-z0-9+.-]*:\/\//i.test(s.trim())){
        var key = m[1].replace(/\*\*/g, "");
        out.push("<div class='tres-kv'><span class='k'>" + esc(key) + "</span><span class='v'>" + traceInlineHtml(m[2]) + "</span></div>");
        return;
      }
      out.push("<div class='tres-ln'>" + traceInlineHtml(s) + "</div>");
    });
    return out.length ? "<div class='tres-pretty'>" + out.join("") + "</div>" : "";
  }

  // 文本返回按行排；超过 200 字先给开头几行，全文折进 details
  function traceTextBody(raw){
    var lines = function(t){
      return t.split(/\r?\n/).map(function(l){
        return "<div class='tres-ln" + (l.trim() ? "" : " gap") + "'>" + esc(l) + "</div>";
      }).join("");
    };
    if(raw.length <= TRES_TEXT_MAX) return "<div class='tres-body'>" + lines(raw) + "</div>";
    var head = raw.slice(0, TRES_TEXT_MAX);
    // 别把一行切成两半：退到最后一个换行（太靠前就算了）
    var nl = head.lastIndexOf("\n");
    if(nl > 40) head = head.slice(0, nl);
    var pv = tracePrettyPreview(head) || head.trim();
    var body = tracePrettyLines(raw) || lines(raw);
    return "<details class='tres-fold'><summary>" +
           "<span class='tres-fold-open'>展开全文（" + raw.length + " 字）</span>" +
           "<span class='tres-fold-close'>收起全文</span>" +
           "</summary>" +
           "<div class='tres-prev'>" + esc(pv) + "</div>" +
           "<div class='tres-body full'>" + body + "</div></details>";
  }

  // 一次返回一张卡：卡头工具名 + 字数 + 类型徽标（JSON / 文本 / 空），正文按类型走
  function traceResultHtml(r){
    r = r || {};
    var raw = r.raw_original != null ? rawRowText(r.raw_original) : rawRowText(r.content);
    var name = String(r.name || "").trim() || "工具";
    var chars = (r.chars === null || r.chars === undefined) ? raw.length : r.chars;
    if(name === "spawn_agent"){
      var receipt = spawnReceiptHtml(raw, {chars: chars, tool_call_id: r.tool_call_id});
      if(receipt) return receipt;
    }
    var tj = tryJson(raw);
    var kind = !raw.trim() ? "空" : (tj.ok ? "JSON" : "文本");
    var cls = kind === "JSON" ? "json" : (kind === "空" ? "empty" : "text");
    var h = "<div class='tres-card'>" +
            "<div class='tres-hd'><span class='tres-name'>" + esc(name) + "</span>" +
            (r.tool_call_id ? "<span class='dim'>" + esc(r.tool_call_id) + "</span>" : "") +
            "<span class='tres-chars'>" + chars + " 字</span>" +
            "<span class='tres-kind " + cls + "'>" + kind + "</span></div>" +
            "<div class='tres-bd'>";
    if(kind === "空") h += "<div class='tres-empty'>（空）</div>";
    else if(kind === "JSON") h += "<div class='tres-json mono'>" + traceJsonTree(tj.v, 0, null) + "</div>";
    else h += traceTextBody(raw);
    h += rawNoteHtml(r);
    return h + "</div></div>";
  }

  // 用户 m17729：临时注入的最后一轮提醒单独成卡，放在它之前跑完的那一步后面。
  function traceInjectionsHtml(tr, at){
    var rows = (tr && tr.injections) || [], h = "";
    rows.forEach(function(inj){
      if(Number(inj.after) !== at) return;
      var body = String(inj.text == null ? "" : inj.text);
      h += "<div class='tstep tinj'><div class='th'>临时注入 · 最后一轮提醒";
      h += "<span class='tk'>" + body.length + " 字</span></div>";
      h += "<div class='tb'><div class='lbl'>注入正文</div>";
      h += "<div class='think mono'>" + esc(body) + "</div></div></div>";
    });
    return h;
  }

  function rawMessageHtml(m, number, pictures){
    var title = m.seg ? (m.seg === "dynamic_tail" ? "动态·" : "注入·") + m.seg : m.role;
    var body = m.raw_original == null && m.content !== undefined ? rawParts(m.content, pictures, m.media_aliases) : rawExactOf(m, pictures);
    var tc = tcRawLine(m);
    return "[" + number + "] " + esc(rawRowLabel(m, title)) + "\n" + rawTrimTail(body) +
      (tc ? "\n" + esc(tc) : "") + "\n\n";
  }
  // 旧决策仅保存了汇总文本。分段用同轮快照，附件只认决策清单，不能借用聊天图片。
  function decisionSnapshotView(record, partition, actual){
    if(!actual || record.decision_wire || actual.historyRows.length || actual.currentRows.length > 1 ||
       actual.currentRows.some(function(m){return typeof m.content !== "string";})) return actual;
    var history = partition.messages.slice(0, partition.bound);
    var current = partition.currentRows.filter(function(m){ return m && !m.seg; });
    var rows = history.concat(current);
    var hasSnapshot = rows.length && (/^dec-/.test(record.event_id || "") || rows.some(snapshotMid));
    if(!hasSnapshot) rows = actual.currentRows;
    var index = new Map(), byRow = new Map(), unmatched = [], note = "";
    rows.forEach(function(m){
      if(m.role !== "user") return;
      var mid = snapshotMid(m);
      if(mid) index.set(mid, index.has(mid) ? null : m);
    });
    var images = record.decision_images, count = Number(record.decision_image_count);
    if(record.decision_images_fallback) note = "决策带图失败，最终回退为纯文字。";
    else if(count > 0){
      if(!Array.isArray(images) || !images.length) note = "决策记录有 " + count + " 张附图，未保存附件清单。";
      else if(images.length !== count) note = "决策附图清单与实际记录张数不符，不能确定所发图片。";
      else images.forEach(function(img){
        img = img || {};
        var mid = String(img.mid != null ? img.mid : img.message_id || "");
        var owner = index.get(mid);
        if(!owner || !img.path){ unmatched.push({mid:mid, image:img}); return; }
        if(!byRow.has(owner)) byRow.set(owner, []);
        byRow.get(owner).push({type:"kira_image_ref", path:img.path, mime:img.mime});
      });
    }
    var projected = rows.map(function(m){
      var refs = (byRow.get(m) || []).slice();
      var parts = Array.isArray(m.content) ? m.content : [{type:"text",text:m.content || ""}];
      var body = [];
      parts.forEach(function(part){
        if(part && ["image_url","image","input_image","kira_image_ref"].indexOf(part.type)>=0){
          var i = refs.findIndex(function(img){return img.path === part.path;});
          if(i>=0) body.push(refs.splice(i,1)[0]);
        } else body.push(part);
      });
      body = body.concat(refs);
      if(body.length===1 && body[0] && body[0].type==="text") body = body[0].text;
      return Object.assign({},m,{content:body,raw_original:body});
    });
    var bound = hasSnapshot ? history.length : 0;
    function chars(list){return list.reduce(function(n,m){return n+rawParts(m.content).length;},0);}
    history = projected.slice(0,bound); current = projected.slice(bound);
    var histChars = chars(history), currentChars = chars(current);
    var sections = actual.sections.map(function(item){
      if(item.key === "history") return Object.assign({},item,{chars:histChars});
      if(item.key === "incoming") return Object.assign({},item,{chars:currentChars});
      return item;
    });
    return Object.assign({},actual,{snapshotRows:!!hasSnapshot, historyRows:history, histCount:history.length,
      currentRows:current,currentCount:current.length,histChars:histChars,currentChars:currentChars,
      sections:sections,unassigned:unmatched,imageNote:note,summaryOnly:!hasSnapshot});
  }
  function decisionImageNote(view, pictures){
    if(!view) return "";
    if(view.imageNote) return esc(view.imageNote);
    return (view.unassigned || []).map(function(item){
      var id = item.mid ? " · message_id: " + esc(item.mid) : "";
      return "未能定位到单条消息的附图" + id + " · " + (item.image.path ? pictures.link(item.image) : "[附件路径未保存]");
    }).join("\n");
  }
  function compactThought(value){
    return String(value == null ? "" : value).split(/\r\n?|\n/).filter(function(line){
      return line.trim().length > 0;
    }).join("\n");
  }

  var RECORD_TRIM_LABELS = {
    not_requested:"未要求", declined:"暂不裁切", missing:"缺少结果", invalid:"格式错误",
    pending:"等待执行", approved:"允许未执行", applied:"已裁切"
  };

  // 列表与详情可能先后到达。只按同会话、同侧、同一份记录推进结算，不从硬线裁切推断。
  function settleRecordTrim(detail, name, decision){
    var record = detail.record, status = record && record.trim_status;
    if(status !== "pending" && status !== "approved") return false;
    var items = decision ? (ctxDecisionsSid === ctxSid ? ctxDecisions : []) : ctxRounds;
    var latest = items.find(function(item){ return item.name === name; });
    if(!latest || (record.event_id && record.event_id !== latest.event_id)) return false;
    if(latest.trim_status !== "applied" && !(status === "pending" && latest.trim_status === "approved")) return false;
    detail.record = Object.assign({}, record, {trim_status:latest.trim_status});
    return true;
  }

  function recordTrimStatusHtml(record){
    var status = record && record.trim_status;
    if(typeof status !== "string" || !Object.prototype.hasOwnProperty.call(RECORD_TRIM_LABELS, status)) return "";
    var source = record.trim_source === "decision" ? "（决策）" : record.trim_source === "reply" ? "（回复）" : "";
    return "<div class='hint trim-status' data-trim-status='" + status + "'>智能裁切：" + RECORD_TRIM_LABELS[status] + source + "</div>";
  }

  // 轮询复用详情节点，只刷新结果行，保留已展开的原文、图片和折叠状态。
  function refreshRecordTrimStatus(row, name, decision){
    var hit = roundRecCache[ctxSid + "|" + name];
    if(!hit || !settleRecordTrim(hit, name, decision)) return;
    var line = row.querySelector(".trim-status");
    if(line) line.outerHTML = recordTrimStatusHtml(hit.record);
  }

  // v17：工具定义是实际输入的一部分。缺失（旧记录）与明确的 0 个工具分开；
  // 字符数由后端按实际 tools 紧凑 JSON 算好，不用这里格式化后的展示文本充数。
  function recordToolUsageInfo(record){
    var r = record || {}, n = Number(r.tool_definition_chars);
    var recorded = r.tool_definition_recorded === true && isFinite(n) && n >= 0;
    var bytes = Number(r.tool_definition_bytes);
    return {recorded:recorded, chars:recorded ? n : 0, bytes:isFinite(bytes) && bytes >= 0 ? bytes : 0,
      count:Number.isFinite(Number(r.tool_definition_count)) ? Number(r.tool_definition_count) : null,
      tokensRaw:Number.isFinite(Number(r.tool_definition_tokens_raw)) ? Number(r.tool_definition_tokens_raw) : null,
      tokensEst:Number.isFinite(Number(r.tool_definition_tokens_est)) ? Number(r.tool_definition_tokens_est) : null};
  }
  function recordToolUsageSection(record){
    var info = recordToolUsageInfo(record);
    return info.recorded && info.chars > 0 ? {key:"tool_definition", label:"工具定义", chars:info.chars} : null;
  }

  // Request definitions are input snapshots, independent of the tools executed in the trace.
  // 图8：不再单独顶一层「请求工具定义 N 次模型调用」，直接并入常驻第一行「① 工具定义」。
  function recordToolDefinitionsInfo(record){
    var info = recordToolUsageInfo(record);
    var calls = Array.isArray(record && record.tool_definition_calls) ? record.tool_definition_calls : [];
    var count = info.count;
    if(count === null && calls.length){
      var first = calls[0] && calls[0].tools;
      count = Array.isArray(first) ? first.length : null;
    }
    return {info:info, calls:calls, count:count === null ? 0 : count};
  }
  function recordToolDefinitionsSub(record){
    var u = recordToolDefinitionsInfo(record);
    if(!u.info.recorded) return "· 未记录";
    // G4（v25）：这个数量是这一轮当时实际发给模型的工具定义，不随之后设置页改勾选而变；
    // 写清「当时」，避免拿历史记录和当前勾选对比时误以为少记了。
    return "· " + u.info.chars + " 字符 · 当时 " + u.count + " 个工具 · 固定内容";
  }
  // v20 G10：工具定义按视图分三档。美化档只给结构化只读工具卡；对照档在卡片底部
  // 再给可展开的原始 JSON；原文档仍保留完整裸 JSON 懒加载。
  function toolDefOf(tool){
    var fn = tool && typeof tool.function === "object" && tool.function ? tool.function : (tool || {});
    return {name:String(fn.name || (tool && tool.name) || "").trim() || "（未命名）",
      desc:String(fn.description || (tool && tool.description) || "").trim(),
      params:fn.parameters || (tool && tool.parameters) || null,
      strict:fn.strict === true || (tool && tool.strict === true), raw:tool};
  }
  function toolDefChars(tool){
    try{ return JSON.stringify(tool).length; }catch(e){ return 0; }
  }
  function toolDefTypeText(schema, depth){
    if(!schema || typeof schema !== "object") return "any";
    var t = schema.type;
    if(Array.isArray(t)) t = t.join("|");
    if(!t && schema.properties) t = "object";
    if(!t && schema.items) t = "array";
    if(!t && schema.enum) t = "enum";
    if(t === "array" && schema.items && (depth || 0) < 4){
      return "array<" + toolDefTypeText(schema.items, (depth || 0) + 1) + ">";
    }
    return String(t || "any");
  }
  function toolDefParams(tool){
    var d = toolDefOf(tool), ps = d.params;
    var props = ps && ps.properties && typeof ps.properties === "object" ? ps.properties : null;
    if(!props) return [];
    var req = Array.isArray(ps.required) ? ps.required : [];
    return Object.keys(props).map(function(name){
      var sc = props[name] && typeof props[name] === "object" ? props[name] : {};
      return {name:name, type:toolDefTypeText(sc, 0), required:req.indexOf(name) >= 0,
        desc:typeof sc.description === "string" ? sc.description : "",
        enumVals:Array.isArray(sc.enum) ? sc.enum : null};
    });
  }
  function recordToolDefCardHtml(tool){
    var d = toolDefOf(tool), params = toolDefParams(tool), chars = toolDefChars(tool);
    var summary = params.map(function(p){ return p.name + ":" + p.type; }).join(" · ") || "无参数";
    var h = "<details class='record-tool-def'>" +
      "<summary><span class='rtd-name'>" + esc(d.name) + "</span>" +
      "<span class='rtd-chars'>" + chars + " 字符</span>" +
      "<span class='rtd-psum'>" + esc(summary) + "</span>" +
      (d.strict ? "<span class='rtd-strict'>严格</span>" : "") + "</summary>" +
      "<div class='rtd-body'>" +
      (d.desc ? "<div class='rtd-desc'>" + esc(d.desc) + "</div>" : "<div class='rtd-desc dim'>（无用途说明）</div>");
    if(params.length){
      h += "<div class='rtd-params'>" + params.map(function(p){
        var badges = "<span class='rtd-type'>" + esc(p.type) + "</span>" +
          "<span class='rtd-req " + (p.required ? "on" : "off") + "'>" + (p.required ? "必填" : "可选") + "</span>";
        return "<div class='rtd-param'><div class='rtd-param-hd'><span class='rtd-pname'>" + esc(p.name) + "</span>" +
          badges + "</div>" +
          (p.desc ? "<div class='rtd-pdesc'>" + esc(p.desc) + "</div>" : "") +
          (p.enumVals ? "<div class='rtd-penum'>可选值：" + esc(p.enumVals.map(function(v){
            return typeof v === "string" ? v : JSON.stringify(v);
          }).join(" / ")) + "</div>" : "") + "</div>";
      }).join("") + "</div>";
    } else {
      h += "<div class='rtd-empty'>无参数</div>";
    }
    return h + "</div></details>";
  }
  function recordToolDefsCardsHtml(call){
    var tools = call && call.tools;
    if(!Array.isArray(tools)) return "";
    if(!tools.length) return "<div class='tail-note'>本次调用没有工具定义。</div>";
    return tools.map(recordToolDefCardHtml).join("");
  }
  function recordToolDefinitionsHtml(record, view){
    var u = recordToolDefinitionsInfo(record), calls = u.calls, body = "";
    var mode = view === "mixed" || view === "raw" ? view : "pretty";
    if(!calls.length){
      body = "<div class='tail-note'>" + (u.info.recorded ? "本次请求没有携带工具定义（0 个工具）。" : "这条记录没有保存工具定义快照。") + "</div>";
    } else {
      body = calls.map(function(call, i){
        var index = call && Number.isSafeInteger(call.index) && call.index > 0 ? call.index : i + 1;
        var label = calls.length > 1 ? ("第 " + index + " 次 · ") : "";
        var tools = call && call.tools;
        if(!Array.isArray(tools)) return "<div class='record-tool-call'><div class='record-tool-call-hd'>" + label + "未记录</div></div>";
        var callTag = calls.length > 1 ? ("第 " + index + " 次") : "";
        var callHeader = callTag ? "<div class='record-tool-call-hd'>" + callTag + "</div>" : "";
        var rawPre = mode === "raw"
          ? "<pre class='rawblk' tabindex='0' aria-label='" + (label || "本次") + "调用的工具定义 JSON' data-tool-call='" + i + "'></pre>"
          : (mode === "mixed"
            ? "<details class='record-tool-raw' data-tool-raw='1'><summary>查看原始 JSON</summary>" +
              "<pre class='rawblk' tabindex='0' aria-label='" + (label || "本次") + "调用的工具定义 JSON' data-tool-call='" + i + "'></pre></details>"
            : "");
        var structured = mode === "raw" ? "" : "<div class='record-tool-defs' data-tool-defs='" + i + "'></div>";
        // G7（v25）：展开后不再写「N 个工具 · 工具名与完整只读定义」这行描述，也不列下方那行工具名；
        // 多调用时只留极简「第 N 次」小标记，工具卡片（工具名 + 字符数 + 参数）与原始 JSON 原样保留。
        return "<div class='record-tool-call'>" +
          callHeader +
          structured + rawPre +
          "</div>";
      }).join("");
    }
    return recordSecFoldHtml("sec:tool", recordSeqTitle("tool", true, false),
      "<span class='dim' title='这一轮实际发给模型的工具定义；之后在设置页改工具勾选不会改变这条历史记录。'>" + esc(recordToolDefinitionsSub(record)) + "</span>", body);
  }

  // Keep large schemas out of the collapsed DOM, including identical requests sent on retries.
  // 工具定义现在只在外层 ① 的 <details> 里：展开它才填 JSON，收起时清空占位。
  function closestRecordToolFold(node){
    var p = node;
    while(p){
      if(p.getAttribute && p.getAttribute("data-context-fold")) return p;
      p = p.parentElement || (p.parentNode && p.parentNode.nodeType === 1 ? p.parentNode : null);
    }
    return node && node.closest ? node.closest("details") : null;
  }
  function bindRecordToolDefinitions(root, calls){
    if(!Array.isArray(calls) || !calls.length) return;
    Array.prototype.forEach.call(root.querySelectorAll("[data-tool-defs]"), function(box){
      var i = Number(box.getAttribute("data-tool-defs"));
      var call = calls[i];
      var outer = closestRecordToolFold(box);
      function updateDefs(){
        if(!outer || !outer.open){
          if(box.innerHTML) box.innerHTML = "";
          return;
        }
        if(!box.innerHTML) box.innerHTML = recordToolDefsCardsHtml(call);
      }
      box._fillToolDefs = updateDefs;
      if(outer && outer.addEventListener) outer.addEventListener("toggle", updateDefs);
      if(outer && outer.open) updateDefs();
    });
    Array.prototype.forEach.call(root.querySelectorAll("[data-tool-call]"), function(pre){
      var i = Number(pre.getAttribute("data-tool-call"));
      var call = calls[i], tools = call && call.tools;
      var near = (pre.closest && pre.closest("details")) || pre.parentElement;
      var inner = near && near.getAttribute && near.getAttribute("data-tool-raw") ? near : null;
      var fold = inner ? closestRecordToolFold(inner) : closestRecordToolFold(pre);
      function update(){
        var visible = !!(fold && fold.open) && (!inner || !!inner.open);
        if(!visible) pre.textContent = "";
        else if(!pre.textContent) pre.textContent = JSON.stringify(tools, null, 2);
      }
      pre._fillToolCall = update;
      if(fold && fold.addEventListener) fold.addEventListener("toggle", update);
      if(inner && inner.addEventListener) inner.addEventListener("toggle", update);
      if(fold && fold.open) update();
    });
  }
  function fillRecordToolCalls(root){
    if(!root || !root.querySelectorAll) return;
    Array.prototype.forEach.call(root.querySelectorAll("[data-tool-defs]"), function(box){
      if(typeof box._fillToolDefs === "function") box._fillToolDefs();
    });
    Array.prototype.forEach.call(root.querySelectorAll("[data-tool-call]"), function(pre){
      if(typeof pre._fillToolCall === "function") pre._fillToolCall();
    });
  }

  // 旧决策可能只存了最终输出；仍归到轨迹内，不再另列结果或实发。
  function recordTrace(record, decision, pretty){
    var tr = record.trace || {}, steps = tr.steps || [];
    if(!decision) return tr;
    var saved = record.decision_raw;
    if(steps.some(function(step){ return step.text && (saved == null || step.text === saved); })) return tr;
    var list = steps.slice(), last = list[list.length - 1];
    var step = last ? Object.assign({}, last) : {index:1,raw_note:"按决策记录展示，未保存逐步轨迹"};
    if(last && last.text){
      if(!saved || pretty) return tr;
      step.decision_output = saved;
    }else if(saved || (pretty && record.decision_reason)){
      step.text = saved || record.decision_reason;
    }else{
      step.raw_note = saved === "" ? "决策模型原始输出为空字符串" : "该记录未保存决策模型原始输出。";
    }
    if(last) list[list.length-1] = step;
    else list.push(step);
    return Object.assign({},tr,{steps:list});
  }

  function stepResultText(row, pictures){
    return row.raw_original != null ? rawExactOf(row, pictures) : rawParts(row.content, pictures, row.media_aliases);
  }
  function traceOutputBody(value, decision){
    var raw = contentText(value);
    if(decision){
      var answer = null;
      try { answer = JSON.parse(raw); } catch(e){}
      var reply = answer && typeof answer.reply === "boolean" ? answer.reply : decision.decision_reply;
      var label = typeof reply === "boolean" ? (reply ? "建议回复" : "建议不回") : "";
      var reason = answer && answer.reason || decision.decision_reason;
      if(reason) return esc([label, reason].filter(Boolean).join(" · "));
    }
    if(!/<msg\b/i.test(raw)) return esc(raw);
    var body = parseAssistant(raw).map(function(msg){
      return esc(msg.text) + msg.emojis.map(function(id){return emojiHtml(id);}).join("");
    }).join("\n");
    return body.trim() ? body : esc(raw);
  }

  function traceToolMediaRows(val){
    if(!val) return [];
    if(Array.isArray(val)) return val;
    if(typeof val === "object"){
      if(Array.isArray(val.media)) return val.media;
      if(Array.isArray(val.media_refs)) return val.media_refs;
      if(Array.isArray(val.items)) return val.items;
    }
    return [];
  }
  function traceOwnMediaHtml(refs, aliases, mixed, r){
    var rows = traceToolMediaRows(refs);
    if(!rows.length) return "";
    var label = "工具附图" + (r && r.name ? " · " + esc(r.name) : "") +
      (r && r.tool_call_id ? " · " + esc(r.tool_call_id) : "");
    if(mixed){
      return "<div class='trace-tool-media'><div class='mixnote'>" + label + "</div>" +
        "<div class='mono rawtxt'>" + esc(JSON.stringify(rows, null, 2)) + "</div></div>";
    }
    var html = thumbsHtml(displayMedia(rows, aliases));
    if(!html) return "";
    return "<div class='mgrp tool trace-tool-media'><div class='mc tool'><div class='mc-bd'>" +
      "<div class='mixnote'>" + label + "</div>" + html + "</div></div></div>";
  }

  function traceHtml(tr, unreported, aliases, mixedPictures, decision){
    var mixed = !!mixedPictures;
    if(!tr || !(tr.steps || []).length) return "";
    var tot = tr.totals || {};
    var steps = tr.steps || [];
    // 展开按钮跟 ①②③ 一样排最左（用户 m33271 图2：④ 的按钮跑到右边去了）
    // 头行跟 ①②③ 共用 .seqh：原来自己一套 .trace-hd，字号/间距/颜色都不同，
    // 用户 m33400 说三档「说了要做一样，结果还是有区别」—— 现在四段一个模子。
    var h = traceInjectionsHtml(tr, 0);
    var dupElapsed = isLegacyDupDecisionElapsed(tr);
    steps.forEach(function(s, i){
      h += "<div class='tstep'><div class='th'>第 " + (s.index || 0) + " 步";
      h += "<span class='tk'>入 " + tokText(s.input_tokens) + " · 出 " + tokText(s.output_tokens) + "</span>";
      var sRep = (s.cached_reported === false) || (s.cached_reported === undefined && !!unreported);
      if(sRep){
        // 用户 m25513：这一步上游没回报缓存，跟上面那格一样写「上游未报」，别只留一个破折号。
        h += "<span class='tk'>命中 上游未报</span>";
      } else if(s.cached_tokens !== null && s.cached_tokens !== undefined){
        var sHit = s.cache_hit;
        if((sHit === null || sHit === undefined) && Number(s.input_tokens) > 0){
          sHit = Number((Number(s.cached_tokens) * 100 / Number(s.input_tokens)).toFixed(1));
        }
        h += "<span class='tk'>命中 " + tokText(s.cached_tokens) +
             (sHit !== null && sHit !== undefined ? "（" + sHit + "%）" : "") + "</span>";
      }
      if(s.time_consumed && !dupElapsed) h += "<span class='tk'>模型调用 " + s.time_consumed + " 秒</span>";
      h += "</div><div class='tb'>";
      if(s.raw_note) h += rawNoteHtml(s);
      var thought = compactThought(s.reasoning);
      if(thought){
        h += "<div class='lbl'>思考</div><div class='think'>" + esc(thought) + "</div>";
      }
      var calls = s.tool_calls || [], results = s.tool_results || [];
      if(calls.length){
        h += "<div class='lbl'>调用工具</div>";
        if(!mixed) h += traceCallHtml(calls);
        else tcOf(s).forEach(function(c){
          var label = [c.name || "工具",c.id,c.raw_note].filter(Boolean).join(" · ");
          h += "<div class='mixnote'>" + esc(label) + "</div><div class='think mono'>" +
               esc(traceArgText(c.args) || "(无参数)") + "</div>";
        });
      }
      var byCall = s.tool_media_by_call && typeof s.tool_media_by_call === "object" ? s.tool_media_by_call : null;
      var hasByCall = !!(byCall && Object.keys(byCall).length);
      var usedByCall = false;
      if(results.length || s.tool_media){
        if(mixed) h += "<div class='mgrp tool'>";
        else if(results.length) h += "<div class='lbl'>工具返回</div>";
        results.forEach(function(r){
          var ownMedia = null;
          if(hasByCall && r && r.tool_call_id && Object.prototype.hasOwnProperty.call(byCall, r.tool_call_id)){
            var own = traceToolMediaRows(byCall[r.tool_call_id]);
            if(own.length){ ownMedia = traceOwnMediaHtml(own, aliases, mixed, r); usedByCall = true; }
          }
          if(!mixed){
            h += traceResultHtml(r);
            if(ownMedia) h += ownMedia;
          } else {
            h += toolLineHtml(["工具返回", "tool", r.name, r.tool_call_id, r.raw_note].filter(Boolean).join(" · "),
              "<div class='mono rawtxt'>" + stepResultText(r, mixedPictures) + "</div>");
            if(ownMedia) h += ownMedia;
          }
        });
        if(s.tool_media && !hasByCall){
          var images = Object.assign({media_aliases:aliases,raw_pictures:mixedPictures},s.tool_media);
          h += toolMediaHtml(images, mixed ? "mixed" : "pretty", mixed);
        }
        if(mixed) h += "</div>";
      }
      var value = s.text;
      if(value){
        var output = mixed ? rawParts(value,mixedPictures) : traceOutputBody(value, i === steps.length - 1 && decision);
        h += "<div class='lbl'>" + (calls.length ? "这一步的文本" : "模型输出") + "</div>" +
             "<div class='think out-blk'>" + output + "</div>";
      } else if(tr.kind === "decision" && i < steps.length - 1 && !s.raw_note && !thought
                && !calls.length && !results.length && !s.tool_media){
        h += "<div class='mixnote'>未记录到本步输出（多为首轮返回空内容或非 JSON 后自动重试）</div>";
      }
      if(mixed && s.decision_output){
        h += "<div class='lbl'>决策模型原始输出</div><div class='think out-blk'>" + rawParts(s.decision_output,mixedPictures) + "</div>";
      }
      h += "</div></div>";
      h += traceInjectionsHtml(tr, Number(s.index || 0));
    });
    // 不重复列“最后实际发出”；模型步骤输出不等于成功发送，实际发送另由 sent 记录。
    // 图8：⑥ agent 轨迹同样收进整条可点的 record-sec-fold，胶囊排在 summary 里。
    return recordSecFoldHtml("sec:trace", recordSeqTitle("trace", true, false), traceChips(tr, unreported), h);
  }

  // 原文模式：agent 执行过程压成纯文本
  function traceInjectionRaw(tr, at){
    var out = "";
    ((tr && tr.injections) || []).forEach(function(inj){
      if(Number(inj.after) !== at) return;
      var body = String(inj.text == null ? "" : inj.text);
      out += "  [临时注入 · 最后一轮提醒] " + body.length + " 字\n" + indent(body) + "\n\n";
    });
    return out;
  }

  function traceRawText(tr, pictures){
    if(!tr || !(tr.steps || []).length) return "(这一轮没有轨迹记录)";
    function text(v){ return pictures ? esc(String(v)) : String(v); }
    function output(value){
      return indent(rawParts(value, pictures));
    }
    var s = text(traceInjectionRaw(tr, 0));
    (tr.steps || []).forEach(function(st){
      var head = "第 " + (st.index || 0) + " 步";
      var meta = "入 " + tokText(st.input_tokens) + " · 出 " + tokText(st.output_tokens);
      if(st.cached_tokens !== null && st.cached_tokens !== undefined) meta += " · 命中 " + tokText(st.cached_tokens);
      if(st.time_consumed) meta += " · 模型调用 " + st.time_consumed + " 秒";
      s += text("┌─ " + head + " " + "─".repeat(Math.max(4, 54 - head.length)) + "\n│  " + meta + "\n└" + "─".repeat(58) + "\n");
      if(st.raw_note) s += text("  [说明] " + st.raw_note + "\n");
      var thought = compactThought(st.reasoning);
      if(thought) s += "  [思考]\n" + text(indent(thought)) + "\n";
      tcOf(st).forEach(function(c){
        var label = [c.name || "工具", c.id, c.raw_note].filter(Boolean).join(" · ");
        s += "  [调用工具] " + text(label) + "\n" + text(indent(traceArgText(c.args) || "(无参数)")) + "\n";
      });
      (st.tool_results || []).forEach(function(x){
        var label = [x.name || "工具", x.tool_call_id, x.raw_note].filter(Boolean).join(" · ");
        s += "  [工具返回] " + text(label) + "\n" + indent(stepResultText(x, pictures)) + "\n";
      });
      if(st.tool_media){
        s += text("  [" + rawRowLabel(st.tool_media, "user") + "]\n") + indent(rawExactOf(st.tool_media, pictures)) + "\n";
      }
      if(st.text) s += "  [这一步的输出]\n" + output(st.text) + "\n";
      if(st.decision_output) s += "  [决策模型原始输出]\n" + output(st.decision_output) + "\n";
      s += "\n" + text(traceInjectionRaw(tr, Number(st.index || 0)));
    });
    return rawTrimTail(s);
  }

  // 原文模式排版用：每行缩进两格（"│   " 那种框线在等宽字体里更好读）
  function indent(t){
    return String(t == null ? "" : t).split("\n").map(function(l){ return "    " + l; }).join("\n");
  }

  // 详情行重新渲染后，把它之前摊开的 ①②③④ 再摊开（用户 m33573：切档后全折回去了）
 function restoreRowFolds(target, name){
    var kept = restoreFolds[name];
    if(!kept) return;
    delete restoreFolds[name];
    var idxs = Array.isArray(kept) ? kept : (kept.bodies || []);
    var bodies = target.querySelectorAll("[data-foldbody]");
    var btns = target.querySelectorAll("[data-fold]");
    idxs.forEach(function(i){
      if(bodies[i]) bodies[i].style.display = "";
      if(btns[i]) btns[i].textContent = "收起";
    });
    // 图8：记录段落的 <details data-context-fold> 展开态按 id 恢复；
    // 恢复后同步 rememberContextFold，再跑一遍展开回调（量高度/补引用/填工具定义）。
    var foldIds = Array.isArray(kept) ? [] : (kept.folds || []);
    if(foldIds.length && target.querySelectorAll){
      var nodes = target.querySelectorAll("details[data-context-fold]");
      var used = [];
      foldIds.forEach(function(id){
        for(var i = 0; i < nodes.length; i++){
          if(used[i]) continue;
          if(nodes[i].getAttribute("data-context-fold") !== id) continue;
          used[i] = 1;
          if(!nodes[i].open){
            nodes[i].open = true;
            if(typeof nodes[i].ontoggle === "function") nodes[i].ontoggle();
            else if(nodes[i].contextKey && typeof rememberContextFold === "function") rememberContextFold(nodes[i].contextKey, true);
          }
          break;
        }
      });
    }
 }

  // v4.35（用户 m19642）：同一条消息在 messages 里是「[00:22] [message_id: X] …」，
  // 到了 user_prompt 里会换成「[Oct 30 2026 00:22 Fri] [message_id: X] …」——逐字比对
  // 永远不相等，③ 于是把本轮那几条画了两遍（图4/图5 的红框重复）。这里统一先按
  // message_id 认人，认不出来再去掉开头的时间戳/日期戳比正文，只比、不动。
  function midOfText(t){
    // 只认消息头；网页 UUID 不能截成开头几位数字，也不能借用引用里的编号。
    var head = String(t == null ? "" : t).replace(/^\s*(?:\[(?!(?:Reply|Forward)\b)[^\[\]\r\n]*?\d{1,2}:\d{2}[^\[\]\r\n]*\]\s*)?/i, "");
    var m = head.match(/^\[message_id:[ \t]*([^\]\r\n]{1,200})\]/i);
    return m ? m[1].trim() : "";
  }
  // 原文档用 rawContent 保留完整 JSON；识别消息只看外层头，不能把多段数组当成 JSON 字符串比。
  function snapshotMid(m){
    if(!m) return "";
    var id = m.message_id == null ? m.platform_message_id : m.message_id;
    if((typeof id === "string" || typeof id === "number") && String(id).trim()) return String(id).trim();
    return midOfText(displayTextOf(m.content === undefined ? m : {raw:m.content}));
  }
  function headlessText(t){
    var s = String(t == null ? "" : t);
    for(var i = 0; i < 3; i++){
      var m = s.match(/^\s*\[(?:\d{1,2}:\d{2}|\d{4}-\d{2}-\d{2}[^\]]*|[A-Z][a-z]{2} \d{1,2} \d{4}[^\]]*)\]\s*/);
      if(!m) break;
      s = s.slice(m[0].length);
    }
    return s.trim();
  }
  function snapshotClock(m, text){
    var head = String(text || "").match(/^\s*\[([^\[\]]+)\]/);
    var hm = head && head[1].match(/(?:^|\s|T)(\d{1,2}:\d{2})(?::\d{2})?(?:\s|$)/);
    if(hm) return hm[1].replace(/^(\d):/, "0$1:");
    var ts = Number(m && m.ts);
    if(ts > 0){
      var d = new Date(ts * 1000);
      return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2);
    }
    return "";
  }
  function sameMsgText(a, b, ma, mb){
    var x = String(a == null ? "" : a), y = String(b == null ? "" : b);
    var ix = ma ? snapshotMid(ma) : midOfText(x), iy = mb ? snapshotMid(mb) : midOfText(y);
    if(ix || iy) return !!ix && !!iy && ix === iy;
    var na = !!ma && ma.role !== "user" && isDecNoteLike(ma);
    var nb = !!mb && mb.role !== "user" && isDecNoteLike(mb);
    if(ma && mb && na !== nb) return false;
    // 旧快照没有主编号时，先排除不同轮次/时刻，再比去时间头后的正文。
    if(ma && mb){
      var ta = Number(ma.ts), tb = Number(mb.ts);
      if(ta > 0 && tb > 0 && ta !== tb) return false;
      var ca = snapshotClock(ma, x), cb = snapshotClock(mb, y);
      if(ca && cb && ca !== cb) return false;
      if(na && nb) return decNoteHead(headlessText(x)).trim() === decNoteHead(headlessText(y)).trim();
      // 相同占位符不是同一个附件的证据。
      if(["media", "media_refs", "files"].some(function(key){
        return JSON.stringify(ma[key] || []) !== JSON.stringify(mb[key] || []);
      })) return false;
    }
    if(x === y) return true;
    return headlessText(x) === headlessText(y);
  }
  // v4.36（用户 m19945 图3）：同一轮里 messages 的消息头是「[01:07] [message_id: …]」，
  // 从 incoming / user_prompt 过来的是框架原样的「[Oct 30 2026 01:07 Fri] …」，一条一个样。
  // 这里把长日期头压成 [HH:MM]，别的字一个不动；决策快照不经过它。
  function tsShortOf(t){
    var s0 = String(t == null ? "" : t);
    return s0.replace(/^\s*\[[A-Z][a-z]{2}\s+\d{1,2}\s+\d{4}\s+(\d{1,2}:\d{2})(?:\s+[A-Z][a-z]{2})?\]/,
                      function(_w, hm){ return "[" + hm + "]"; });
  }
  // v4.65（用户 m36008）：注记发出去时带「[HH:MM] [对当前聊天消息的决策建议] 」前缀，
  // 认注记、画原文都先把这两截剥掉，别把声明画两遍。
  function decNoteHead(t){
    var s0 = String(t == null ? "" : t).replace(/^\s+/, "");
    for(var k0 = 0; k0 < 3; k0++){
      var m0 = s0.match(/^\[(\d{1,2}:\d{2})\]\s*/);
      if(!m0) break;
      s0 = s0.slice(m0[0].length);
    }
    var d0 = s0.match(/^\[\s*(?:对当前聊天消息的决策建议|对以上聊天记录的决策建议)\s*\]\s*/);
    if(d0) s0 = s0.slice(d0[0].length);
    return s0;
  }
  // v4.36（用户 m19945）：原文档在美化档的 isDecNoteRow 赋值之前就要认注记，抽到外面来。
  function isDecNoteLike(m){
    if(!m) return false;
    if(m.decnote === true) return true;
    if(String(m.name || m.who || "") === DEC_NOTE_NAME) return true;
    var dec9 = String(rawContent(m.content) || "");
    if(dec9.indexOf("[决策记录]") === 0) return true;
    if(String(m.role || "") !== "assistant") return false;
    var hd9 = decNoteHead(dec9);
    return hd9.indexOf("建议回复") === 0 || hd9.indexOf("建议不回") === 0
      || hd9.indexOf("判定要回") === 0 || hd9.indexOf("判定不回") === 0;
  }
  // 用户 m20315：工具回调（nai 出图这类异步结果）是插件替 bot 写进窗口的一条
  // assistant 消息，名字是「工具回调·<工具>」，正文前面带一句「【工具回调 x】」声明。
  // 页面要按 assistant 画它（不是 user），声明剥掉，名字用工具名。
  function isToolNoteMsg(m){
    if(!m) return false;
    if(m.toolnote === true || m.tnote === true) return true;
    return String(m.name || "").indexOf("工具回调·") === 0;
  }
  function toolNoteBody(t){
    // 快照里的工具回调正文前面还有 stamp_assistant_time 补的 [HH:MM]，
    // 声明要连时间一起认，时间留着（卡片头部要用），只剥声明。
    return String(t == null ? "" : t).replace(/^(\s*\[\d{1,2}:\d{2}\]\s*)?【工具回调[^】]*】\s*/,
      function(_w, ts){ return ts || ""; });
  }

  // 本地前缀只作独立对比提示，绝不决定消息所属轮次；上游 token 才是缓存实测。
  function localPrefixLen(r){
    var rec=r || {}, msgs=Array.isArray(rec.messages) ? rec.messages : [];
    if(rec.cache_comparable===false) return -1;
    if(typeof rec.cache_prefix_len==="number" && Number.isFinite(rec.cache_prefix_len))
      return Math.max(0,Math.min(Math.floor(rec.cache_prefix_len),msgs.length));
    var flags=typeof rec.cache_tail_flags==="string" ? rec.cache_tail_flags : "", n=0;
    if(!flags) return -1;
    while(n<msgs.length && flags.charAt(n)==="h") n++;
    return n;
  }

  // Trust only the ownership shape emitted by staging, never message text.
  function replyRoundSource(rec, msgs){
    var s=rec.round_input, rows=rec.incoming_messages;
    if(!s || s.version!==1 || !Number.isInteger(s.history_bound) || s.history_bound<0 || s.history_bound>msgs.length || !Array.isArray(rows)) return null;
    if(!rows.every(function(m){return m && m.role==="user" && !m.seg && typeof m.content==="string" && m.content.trim();})) return null;
    if(s.kind==="chat" && (rows.length || s.history_bound<msgs.length)) return s;
    if(s.kind==="subagent_return" && rows.length===1 &&
       (s.history_bound===msgs.length || s.window_checked===true)) return s;
    return null;
  }

  // Decoration only: never infer provenance from a user-supplied Notice string.
  function subagentNoticeParts(raw){
    raw = String(raw == null ? "" : raw);
    var head = /^(?:\[(\d{1,2}:\d{2}(?::\d{2})?)\][ \t]*)?Notice \[user_id:[^\]\r\n]+\] \| Subagent turn finished \(agent_id: [^,\r\n]+, name: ([^\r\n]*), turn: \d+, status: (done|error|stopped|interrupted)\):[ \t]*(?:\r?\n|$)/.exec(raw);
    if(!head) return null;
    var labels = {done:"已完成",error:"失败",stopped:"已停止",interrupted:"已中断"};
    return {title:head[2].trim() || "子代理",at:head[1] || "",status:labels[head[3]],body:raw.slice(head[0].length),raw:raw};
  }
  function subagentReturnParts(m, origin){
    if(origin !== "subagent_return" || !m || m.role !== "user" || typeof m.content !== "string") return null;
    return subagentNoticeParts(m.content);
  }
  // 仅作美化装饰：宿主原生子代理完成通知在窗口/历史里没有来源元数据时，
  // 仍然可以按固定 Notice 形态画成子代理回传卡片；不参与任何归属/判重。
  function subagentNoticeRaw(m){
    if(!m || m.role !== "user") return "";
    if(typeof m.content === "string" && m.content) return m.content;
    if(typeof m.raw === "string" && m.raw) return m.raw;
    if(typeof m.raw_original === "string" && m.raw_original) return m.raw_original;
    if(typeof m.text === "string" && m.text) return m.text;
    return "";
  }
  function subagentNoticeOf(m){
    var raw = subagentNoticeRaw(m);
    return raw ? subagentNoticeParts(raw) : null;
  }

  // Old records keep their inferred boundary; new replies use actual batch ownership.
  function segBoundX(r){
    var rec=r || {}, msgs=Array.isArray(rec.messages) ? rec.messages : [];
    if(String(rec.outcome || "")==="trim" || String(rec.trigger_reason || "")==="trim" || rec.trim_only===true) return msgs.length;
    var dec=String(rec.outcome || "")==="decision" || String(rec.trigger_reason || "")==="decision" || rec.decision_only===true;
    if(dec){
      for(var di=msgs.length-1;di>=0;di--) if(msgs[di] && msgs[di].role!=="user" && isDecNoteLike(msgs[di])) return di+1;
      return 0;
    }
    var explicit=replyRoundSource(rec,msgs);
    if(explicit) return explicit.history_bound;
    var source=Array.isArray(rec.incoming_messages) ? rec.incoming_messages :
      (Array.isArray(rec.user_prompt_parts) ? rec.user_prompt_parts : []).map(function(p){return {role:"user",content:p && p.text};});
    var upper=msgs.length;
    source.forEach(function(m){
      if(!m) return;
      var body=rawContent(m.content), mid=m.role==="user" ? snapshotMid(m) : "";
      for(var i=0;i<upper;i++){
        var old=msgs[i];
        if(!old || old.role!==m.role) continue;
        // 只有确切同源本轮消息能排除其后的本轮已发输出，历史最后 note 不是上界。
        var exactNote=m.role!=="user" && isDecNoteLike(m) && isDecNoteLike(old) && Number(m.ts)>0 && Number(old.ts)===Number(m.ts) &&
          sameMsgText(rawContent(old.content),body,old,m);
        if(exactNote || (mid && snapshotMid(old)===mid)){upper=i;break;}
      }
    });
    for(var ai=upper-1;ai>=0;ai--){
      var reply=msgs[ai];
      if(reply && reply.role==="assistant" && !isDecNoteLike(reply) && !isToolNoteMsg(reply) && String(rawContent(reply.content) || "").trim()) return ai+1;
    }
    return 0;
  }

  // VM 的 text/media 与 ownership projection 是两层，绝不从 VM.media 猜归属。
  // m.display 也可能是旧的完整 VM；显式空数组必须一路保留到 displayOf。
  function snapshotDisplay(m, vm){
    function projection(d){
      return d && typeof d === "object" && !Array.isArray(d) &&
        (typeof d.own_media_known === "boolean" || Array.isArray(d.own_media) ||
         Array.isArray(d.unassigned_media) || typeof d.own_body === "string" ||
         Object.prototype.hasOwnProperty.call(d, "direct_reply")) ? d : null;
    }
    var md = m && m.display;
    var view = md && !projection(md) ? md : (vm || {});
    // Incoming display rows may have been unpacked or filtered independently.
    var reminders = m && m.mdp_reminders;
    if(!reminders && m && Array.isArray(view.mdp_reminders) && view.role === m.role && !isToolNoteMsg(view) &&
       rawContent(m.content) === (view.content === undefined ? rawOf(view) : rawContent(view.content))){
      reminders = view.mdp_reminders;
    }
    if(reminders && isToolNoteMsg(m)) reminders = null;
    return {view:view, reminders:reminders, display:projection(md) || projection(view.display) || undefined};
  }
  function detailCardRow(m, vm, pictures, aliases, mode){
    var pj = snapshotDisplay(m, vm || m._displayView), dm = pj.view || {};
    var role = m.role || dm.role || "user", d = pj.display;
    // 旧投影可能只提供显示附件，不能拿另一份正文替换这条消息。
    var same = dm.role === role && (dm.raw_original != null || dm.raw != null || dm.content != null);
    var text = same && typeof dm.text === "string" ? dm.text : tsShortOf(contentText(m.content));
    if(role !== "user") text = tidyBody(text);
    var tool = isToolNoteMsg(m) || isToolNoteMsg(dm);
    var original = mode === "pretty" && d && d.orig_media && d.orig_media.length;
    var media = (original && d.orig_media) || (dm.media && dm.media.length ? dm.media : m.media) || [];
    if(original) text = stripDeriveNote(text);
    if(tool){
      text = toolNoteBody(text);
      if(media.length){
        text = stripMediaTags(text, media.length);
        d = {own_media_known:true, own_media:media, unassigned_media:[], own_body:text, direct_reply:null, source:"tool_note"};
      }
    }
    var raw = m.raw_original != null ? m.raw_original : m.content;
    if(raw == null && dm.raw_original != null) raw = dm.raw_original;
    var calls = tcOf(m);
    if(!calls.length && dm.tc) calls = dm.tc;
    return normDecNote(Object.assign({},dm,m,{
      role:role, text:text, chars:text.length, raw:rawParts(raw), raw_original:raw, raw_pictures:pictures,
      media:displayMedia(media, aliases), media_aliases:m.media_aliases || dm.media_aliases || aliases,
      display:d, origMedia:!!original, files:m.files && m.files.length ? m.files : dm.files || [],
      mdp_reminders:tool ? null : pj.reminders, tc:calls, tools:calls.length || dm.tools || m.tools || 0,
      who:tool ? m.name || dm.name : m.who || dm.who || m.name || dm.name || "",
      name:m.name || dm.name || "", gnick:m.gnick || dm.gnick || "", at:m.at || dm.at || "",
      tool_media:m.tool_media || dm.tool_media, tool_call_id:m.tool_call_id || dm.tool_call_id || ""
    }));
  }
  function carrySnapshotDisplay(m, vm){
    var d = snapshotDisplay(m, vm), media = d.view.media, files = d.view.files;
    // v4.34（用户 m01303）：快照里的 [文件] 一直是裸文本——后端把文件名/大小投影到了
    // 显示层（files），这里只搬 display / media，files 被丢在半路，卡片就画不出来。
    var hasFiles = Array.isArray(files) && files.length && !(m.files || []).length;
    if(vm || d.display || (Array.isArray(media) && media.length && !(m.media || []).length) || hasFiles || d.reminders !== m.mdp_reminders){
      var out = Object.assign({}, m);
      if(vm && !out._displayView) out._displayView = vm;
      if(d.display) out.display = d.display;
      if(d.reminders !== m.mdp_reminders) out.mdp_reminders = d.reminders;
      if(Array.isArray(media) && media.length && !(m.media || []).length) out.media = media;
      if(hasFiles) out.files = files;
      return out;
    }
    return m;
  }
  // Only a trusted return can promote a legacy message part to a handoff.
  function legacyHandoff(rec, part){
    if(part.name === "pm-subagent-return-note") return true;
    return part.name === "message" && /^\s*交接提醒[：:]/.test(part.text) &&
      ((rec.round_input && rec.round_input.kind === "subagent_return") ||
       (rec.trigger_reason === "subagent_completed" && (rec.incoming_messages || []).some(subagentNoticeOf)));
  }

  // Headers and reminder tags belong to their adjoining cards. Keep the exact
  // original bytes (including line endings) for the assembled and mixed views.
  function detailSegmentRows(parts, group){
    var rows = [], pending = "", title = "";
    parts.forEach(function(p){
      if(!p || typeof p.text !== "string" || !p.text) return;
      var name = String(p.name || ""), text = p.text;
      if(name === "pm-seg-head" || name === "dynamic_context_start"){
        if(name === "pm-seg-head") title = text;
        pending += text;
        return;
      }
      if(name === "dynamic_context_end" || !text.trim()){
        if(rows.length && !pending) rows[rows.length-1].content += text;
        else pending += text;
        return;
      }
      var kind = name === "pm-subagent-return-note" ? "handoff" :
        p.kind || (RAW_DYNAMIC_NAMES[name] ? "dynamic" : "injection");
      var content = pending + text;
      var header = /^\s*##[ \t]+([^\r\n]+)/.exec(text);
      var row = {role:"user", seg:kind === "injection" ? name || "injection" : "dynamic_tail",
        segname:name, kind:kind, source:p.source, observationId:group.id, at:group.at, after:group.after,
        head:kind === "handoff" ? "交接提醒" : title || (header ? header[1].trim() : ""),
        content:content, mdp_reminders:p.mdp_reminders, media:p.media, media_refs:p.media_refs,
        media_aliases:p.media_aliases};
      if(name === "dynamic_tail" && kind === "dynamic" && !title){
        dynamicRows(content).forEach(function(d){rows.push(Object.assign({},row,d));});
      } else rows.push(row);
      pending = title = "";
    });
    if(pending) rows.push({role:"user",seg:"pm-seg-head",kind:"injection",content:pending,
      observationId:group.id,at:group.at});
    return rows;
  }

  function detailSegments(rec){
    var observations = Array.isArray(rec.observations) ? rec.observations :
      (rec.request_snapshot && rec.request_snapshot.observations);
    var observed = Array.isArray(observations), groups = [], seen = new Set();
    if(observed){
      observations.forEach(function(group){
        if(!group || !Array.isArray(group.parts) || (group.id && seen.has(group.id))) return;
        if(group.id) seen.add(group.id);
        groups.push({at:group.at,rows:detailSegmentRows(group.parts,group)});
      });
      groups.sort(function(a,b){return a.at-b.at;});
    } else {
      var parts = [], relocated = rec.system_relocated || "";
      (Array.isArray(rec.user_prompt_parts) ? rec.user_prompt_parts : []).forEach(function(p){
        if(!p || !p.name || !p.text) return;
        if(legacyHandoff(rec,p)) parts.push(Object.assign({},p,{kind:"handoff"}));
        else if(p.name !== "message") parts.push(p);
      });
      var rows = detailSegmentRows(parts,{});
      if(relocated && !parts.some(function(p){
        return RAW_DYNAMIC_NAMES[p.name] && String(p.text).trim() === String(relocated).trim();
      })){
        var moved = detailSegmentRows([{name:"dynamic_tail",text:relocated}],{});
        moved.forEach(function(m){m.legacyRelocated = true;});
        rows = rec.prompt_positions && rec.prompt_positions.actual === "head" ? moved.concat(rows) : rows.concat(moved);
      }
      // Legacy parts may be separated by real messages, so find each separately.
      rows.forEach(function(row){groups.push({rows:[row]});});
    }
    return {observed:observed,groups:groups,rows:groups.flatMap(function(g){return g.rows;})};
  }

  // All three detail modes use the same projection without modifying the snapshot.
  function snapshotPartition(r){
    var rec=r || {}, msgs=Array.isArray(rec.messages) ? rec.messages.slice() : [];
    var trim=String(rec.outcome || "")==="trim" || String(rec.trigger_reason || "")==="trim" || rec.trim_only===true;
    var dec=String(rec.outcome || "")==="decision" || String(rec.trigger_reason || "")==="decision" || rec.decision_only===true;
    var segments=detailSegments(rec), segInj=trim ? [] : segments.rows;
    var source=[], incoming=[], tail=[];
    if(!trim){
      var parts=(Array.isArray(rec.user_prompt_parts) ? rec.user_prompt_parts : []).filter(function(p){
        return p && typeof p.text === "string" && p.text.trim();
      });
      var handoffs=new Set(segInj.filter(function(s){return s.kind === "handoff";})
        .map(function(s){return s.content.trim();}));
      function isChat(p){
        return (!p.name || p.name === "message") && !handoffs.has(p.text.trim());
      }
      if(Array.isArray(rec.incoming_messages)){
        // Some legacy records mirrored every prompt into incoming_messages.
        // Do not filter real chat by text alone: require an exact ordered mirror.
        var mirror=parts.length===rec.incoming_messages.length && parts.some(isChat) &&
          rec.incoming_messages.every(function(m,i){return m && m.role === "user" && m.content === parts[i].text;});
        source=rec.incoming_messages.filter(function(m,i){
          if(!m || m.seg) return false;
          if(mirror) return isChat(parts[i]);
          return !(i && m.role === "user" && typeof m.content === "string" && handoffs.has(m.content.trim()) &&
            subagentNoticeOf(rec.incoming_messages[i-1]));
        });
        if(source.length !== rec.incoming_messages.length) rec=Object.assign({},rec,{incoming_messages:source});
      } else {
        source=parts.filter(isChat).map(function(p){return {role:"user",content:p.text,mdp_reminders:p.mdp_reminders};});
        if(!parts.length && dec) source=decTranscriptLines(rec).map(function(p){return {role:p.role,content:p.text};});
        if(!parts.length && !source.length && rec.user_prompt) source=splitIncoming(rec.user_prompt).map(function(t){return {role:"user",content:t};});
      }
    }
    var explicit=!trim && !dec ? replyRoundSource(rec,msgs) : null;
    var bound=segBoundX(rec), suffix=msgs.slice(bound);
    // 同一条本轮注记的重复投影排到触发消息后；独立存储注记仍全部保留。
    if(!dec){
      while(suffix.length && isDecNoteLike(suffix[suffix.length-1])){
        var last=suffix[suffix.length-1];
        if(!source.some(function(m){return m && m.role===last.role && Number(last.ts)>0 && Number(m.ts)===Number(last.ts) &&
          sameMsgText(rawContent(last.content),rawContent(m.content),last,m);})) break;
        tail.unshift(suffix.pop());
      }
    }
    var used={}, viewByIndex={};
    // 用户 m11094 第 2 条：③ 的显示投影只属于真实消息。以前按 source 下标硬对，
    // 注入段排在前面时会把消息的投影吃到自己身上，美化档就重复画一遍正文。
    // 回复详情可能只投影了末条 message，而 source 含整批入站及注记。按身份逐次配对；
    // 没有编号的旧投影仅在条数一致且角色不冲突时按位使用。
    var views=Array.isArray(rec.incoming_display_messages) ? rec.incoming_display_messages : [];
    var aligned=views.length===source.filter(function(m){return m && !m.seg;}).length;
    var byId=Object.create(null), slot=0;
    views.forEach(function(vm){
      var mid=snapshotMid(vm);
      if(!mid) return;
      var key=(vm.role || "user")+":"+mid;
      (byId[key] || (byId[key]=[])).push(vm);
    });
    var vmOf=source.map(function(m){
      if(!m || m.seg) return;
      var vm=views[slot++], role=m.role || "user", queue=byId[role+":"+snapshotMid(m)];
      if(queue && queue.length) return queue.shift();
      if(aligned && vm && !snapshotMid(vm) && (!vm.role || vm.role===role)) return vm;
    });
    // ③ 本轮消息里的引用按本轮自己的投影取图，别用②历史里同一 id 的旧投影。
    source.forEach(function(m, i){
      var vm = vmOf[i];
      if(!m || m.seg || (explicit && explicit.kind==="subagent_return")) return;
      var mid = snapshotMid(m);
      if(!mid) return;
      var media = (vm && vm.media) || m.media || [];
      var ts = String(m.ts || "").trim();
      if(!ts){ var tm = String(m.text || m.content || "").match(/^\[(\d{1,2}:\d{2})\]/); if(tm) ts = tm[1]; }
      var rawSrc = (vm && vm.raw);
      if(rawSrc && typeof rawSrc !== "string") rawSrc = (vm && vm.text) || "";
      var raw = String(rawSrc || displayTextOf({raw:m.content}));
      var body = raw.indexOf("|") >= 0 ? raw.slice(raw.indexOf("|") + 1).trim() : raw;
      var nm = String((vm && vm.name) || m.name || "").replace(/\s+/g, " ").trim();
      if(!nm){
        var nm2 = raw.match(/user_nickname:\s*([^,\]]+)/);
        if(nm2) nm = nm2[1].trim();
      }
      // 用户本轮（G3）：引用卡头也显示「昵称 · 群昵称」；nm 本身保持纯昵称。
      var gn = String((vm && vm.gnick) || m.gnick || "").trim();
      if(!gn) gn = gnickOfRaw(raw);
      QUOTE_IDX[mid] = quoteEntryOf({name: nm, gnick: gn, ts: ts,
        display: {own_media_known: false, own_media: [], unassigned_media: media, direct_reply: null, source: "incoming"}},
        body);
    });
    source.forEach(function(m,i){
      if(!m) return;
      var vm=vmOf[i];
      if(explicit){ incoming.push(carrySnapshotDisplay(m,vm)); return; }
      // 优先消费③内的一次投影；②同文不是本轮身份，跨界必须有明确 id / exact ts。
      var match=-1;
      for(var j=bound;j<msgs.length;j++){
        if(!used[j] && msgs[j] && String(msgs[j].role || "user")===String(m.role || "user") &&
           sameMsgText(rawContent(msgs[j].content),rawContent(m.content),msgs[j],m)){match=j;break;}
      }
      if(match<0) for(var h=0;h<bound;h++){
        var old=msgs[h];
        if(used[h] || !old || String(old.role || "user")!==String(m.role || "user")) continue;
        var oldId=snapshotMid(old), newId=snapshotMid(m);
        if(((oldId && newId && oldId===newId) || (!oldId && !newId && Number(old.ts)>0 && Number(old.ts)===Number(m.ts))) &&
           sameMsgText(rawContent(old.content),rawContent(m.content),old,m)){match=h;break;}
      }
      if(match>=0){
        viewByIndex[match]=carrySnapshotDisplay(m,vm);
        used[match]=true;return;
      }
      incoming.push(carrySnapshotDisplay(m,vm));
    });
    var current=trim ? [] : suffix.concat(incoming,tail).map(function(m){
      var at=msgs.indexOf(m), canonical=carrySnapshotDisplay(m,(rec.display_messages || [])[at]);
      return carrySnapshotDisplay(canonical,viewByIndex[at]);
    });
    var stat=typeof rec.system_static==="string" ? rec.system_static : (rec.system_prompt || "");
    function chars(rows){return rows.reduce(function(n,m){
      if(!m) return n;
      if(typeof m.content === "string") n+=m.content.length;
      else if(m.content !== null && m.content !== undefined) n+=JSON.stringify(m.content).length;
      if(m.tool_calls && m.tool_calls.length) n+=JSON.stringify(m.tool_calls).length;
      return n;
    },0);}
    // A legacy snapshot could already contain the relocated block in its input.
    // Explicit observations, even identical ones, retain their own provenance.
    if(!segments.observed && rec.system_relocated && current.some(function(m){
      return m && rawRowText(m.content).includes(rec.system_relocated);
    })) segInj=segInj.filter(function(m){return !m.legacyRelocated;});
    var histRows=msgs.slice(0,bound);
    var pluginRows=segInj.filter(function(m){return m.kind === "injection";});
    var segCount=pluginRows.length, pluginChars=chars(pluginRows);
    var hc=chars(histRows), plainChars=chars(current), injChars=chars(segInj);
    var cc=plainChars+injChars, prefix=localPrefixLen(rec);
    var sections=trim ? [{key:"history",label:"历史消息",chars:hc}] : [
      {key:"system",label:"系统提示词",chars:String(stat).length},
      {key:"history",label:"历史消息",chars:hc},
      {key:"incoming",label:explicit ? "本轮输入（按事件）" : "本轮输入（含重送）",chars:plainChars},
      {key:"injection",label:"注入部分",chars:pluginChars},
      {key:"dynamic",label:"动态段",chars:injChars-pluginChars}
    ];
    return {messages:msgs,bound:bound,currentRows:current,historyChars:hc,currentChars:cc,
      histRowCount:histRows.length,segments:segments,
      injRows:segInj,injChars:injChars,plainChars:plainChars,relocated:"",
      currentCount:current.length,currentMsgCount:current.length,roundInputKind:explicit ? explicit.kind : "",
      segCount:segCount,dynCount:segInj.length-segCount,segTotal:segInj.length,
      prefixKnown:!trim && prefix>=0,prefixLen:prefix,sections:sections,trim:trim};
  }

  // ---- 2026-12-15 原文模式：优先展示实际发送的 assembled 组装消息 ----
  var RAW_DYNAMIC_NAMES = { sessions:1, chat_env:1, time:1, memory:1, dynamic_tail:1, dynamic_context_start:1, dynamic_context_end:1 };

  function rawExactOf(m, pictures){
    if(m && Object.prototype.hasOwnProperty.call(m, "raw_original") && m.raw_original !== null && m.raw_original !== undefined)
      return rawParts(m.raw_original, pictures, m.media_aliases);
    if(m && m.role === "user" && m.raw === "" && m.text) return rawParts(m.text, pictures);
    if(m && m.raw != null) return rawParts(m.raw, pictures, m.media_aliases);
    return rawParts(rawOf(m), pictures);
  }
  function rawHasExact(m){
    return !!(m && (m.raw_original != null || m.raw != null));
  }

  function rawTextPart(p){
    return p && (p.type === "text" || p.type === "input_text" || p.type === "output_text") && typeof p.text === "string";
  }
  function rawRowText(v){
    if(Array.isArray(v)) return v.filter(rawTextPart).map(function(p){return p.text;}).join("");
    return typeof v === "string" ? v : (v == null ? "" : String(v));
  }

  // Split text only. In particular, an image just before an injected suffix is
  // still owned by the chat row, even though both have the same text offset.
  function rawWithoutRanges(content, ranges){
    var offset = 0;
    function remaining(text){
      var from = offset, cursor = 0, out = "";
      offset += text.length;
      ranges.forEach(function(r){
        if(r.end <= from || r.start >= offset) return;
        if(r.start > from) out += text.slice(cursor,r.start-from);
        cursor = Math.min(text.length,r.end-from);
      });
      return out + text.slice(cursor);
    }
    if(typeof content === "string") return remaining(content);
    var out = [];
    content.forEach(function(p){
      if(!rawTextPart(p)){out.push(p); return;}
      var text = remaining(p.text);
      if(text) out.push(text === p.text ? p : Object.assign({},p,{text:text}));
    });
    return out;
  }

  // Observations are positions in the request snapshot, not extra messages.
  // Match within a single wire row, never across roles or history boundaries.
  function rawDetailSplit(rec, historyRows, currentRows, segments){
    // The final user of a verified decision may be followed by a history note.
    // Only inspect history with an explicit boundary, and keep each row in place.
    var inHistory = rec.decision_wire && segments.observed &&
      segments.groups.some(function(g){return g.at > 0 && g.at <= historyRows.length;});
    var rows = inHistory ? historyRows.concat(currentRows) : currentRows;
    var historyCount = inHistory ? 0 : historyRows.length;
    var history = inHistory ? [] : historyRows;
    var snapshot = rec.request_snapshot && rec.request_snapshot.messages;
    var incoming = Array.isArray(rec.incoming_messages) ? rec.incoming_messages : [];
    if(Array.isArray(snapshot)) incoming = snapshot.slice(historyCount);
    else if(rec.decision_wire && !historyCount) incoming = (rec.messages || []).concat(incoming);
    var wire = rows.map(function(m){return {row:m,text:rawRowText(m.content),ranges:[]};});
    function anchor(index){
      var row = incoming[index];
      return row && row.role === "user" ? rawRowText(row.raw_original ?? row.content ?? row.raw) : "";
    }
    function locate(group, cards, needle){
      if(!needle || !needle.trim()) return false;
      var at = group.at - historyCount;
      var anchored = segments.observed && Number.isInteger(at);
      var first = 0, last = wire.length-1;
      if(anchored && incoming.length){
        // Extra rows can be pure injections; one packed row can also contain
        // multiple input messages. Never use a snapshot offset as a string index.
        first = Math.max(0,at-1+Math.min(0,wire.length-incoming.length));
        last = Math.min(last,at+Math.max(0,wire.length-incoming.length));
      }
      for(var i=first;i<=last;i++){
        var w = wire[i], text = w.text;
        if(typeof w.row.content !== "string" && !Array.isArray(w.row.content)) continue;
        if(w.row.role !== "user" && w.row.tag !== "dynamic" && w.row.tag !== "relocated") continue;
        var lower = 0, upper = text.length;
        if(anchored){
          var packed = wire.length < incoming.length;
          var left = i < at || packed ? anchor(at-1) : "";
          var right = i >= at || packed ? anchor(at) : "";
          if(left && text.includes(left)) lower = text.indexOf(left)+left.length;
          if(right && text.includes(right)) upper = text.lastIndexOf(right);
        } else if(anchor(i) === text) continue;
        var start = text.indexOf(needle,lower);
        while(start>=0 && start+needle.length<=upper){
          var end = start+needle.length;
          if(!segments.observed && cards[0].kind === "dynamic"){
            var open = /<system_reminder>\s*$/.exec(text.slice(0,start));
            var close = /^\s*<\/system_reminder>/.exec(text.slice(end));
            if(open) start = open.index;
            if(close) end += close[0].length;
          }
          if(!w.ranges.some(function(r){return start<r.end && end>r.start;})){
            w.ranges.push({start:start,end:end,cards:cards});
            return true;
          }
          start = text.indexOf(needle,end);
        }
      }
      return false;
    }
    segments.groups.forEach(function(group){
      var cards = group.rows, whole = cards.map(function(m){return m.content;}).join("");
      if(locate(group,cards,whole)) return;
      // Historical records can omit wrapper tags or normalize separators. Only
      // return bytes recovered from the request, never paste a missing segment.
      cards.forEach(function(m){
        if(cards.length>1 && locate(group,[m],m.content)) return;
        if(!segments.observed && m.content.trim() !== m.content) locate(group,[m],m.content.trim());
      });
    });
    var base = [], injections = [];
    wire.forEach(function(w,index){
      var m = w.row, ranges = w.ranges, text = w.text;
      var target = inHistory && index < historyRows.length ? history : base;
      if(!ranges.length){target.push(m); return;}
      ranges.sort(function(a,b){return a.start-b.start;});
      // A pure injection row may have unclaimed separator whitespace. Never
      // absorb an actual blank message, nor shift the first card boundary.
      var chat = anchor(index);
      var onlySegments = !(chat && !chat.trim()) && !text.slice(0,ranges[0].start).trim() &&
        ranges.every(function(r,i){return !text.slice(r.end,ranges[i+1]?.start).trim();});
      ranges.forEach(function(r,i){
        var cardStart = r.start, next = ranges[i+1];
        if(!segments.observed || onlySegments){
          if(!i && !text.slice(0,r.start).trim()) r.start = 0;
          var end = next ? next.start : text.length;
          if(!text.slice(r.end,end).trim()) r.end = end;
        }
        var pos = r.start;
        r.cards.forEach(function(card,j){
          var until = j === r.cards.length-1 ? r.end : cardStart+card.content.length;
          cardStart = until;
          injections.push(Object.assign({},card,{content:text.slice(pos,until)}));
          pos = until;
        });
      });
      var body = rawWithoutRanges(m.content,ranges);
      if(target === base && !body.length && !(m.tool_calls || []).length) return;
      var row = Object.assign({},m,{content:body});
      if(m.raw_original != null) row.raw_original = body;
      target.push(row);
    });
    return {history:history,base:base,injections:injections};
  }

  function verifiedHistoryBound(rec, rows, partition){
    var messages = rec.messages;
    if(!Array.isArray(messages) || !messages.length || messages.length > rows.length) return null;
    // 老回复没有 history_bound。先逐条验证整个窗口，再借用它的分界，不借用它的正文。
    var consistent = messages.every(function(m,i){
      var sent = rows[i];
      if(!m || m.role !== sent.role || rawRowText(m.content) !== rawRowText(sent.content)) return false;
      var id = snapshotMid(m);
      if(id && snapshotMid(sent) !== id) return false;
      if(m.tool_call_id !== sent.tool_call_id) return false;
      return rawParts(m.content) === rawParts(sent.content);
    });
    return consistent ? (partition ? partition.bound : segBoundX(rec)) : null;
  }

  function dynamicRows(text){
    if(!text) return [];
    // 不重建提醒标签：把开标签留给后一段，保留分隔符和闭标签。
    var headings = Array.from(text.matchAll(/^ {0,3}##[ \t]+([^\r\n]+)/gm));
    if(!headings.length) return [{role:"user",seg:"dynamic_tail",head:"",content:text}];
    var starts = headings.map(function(h,i){
      if(!i) return 0;
      var open = text.slice(0,h.index).match(/<system_reminder>\s*$/);
      return open ? open.index : h.index;
    });
    return headings.map(function(h,i){
      return {role:"user",seg:"dynamic_tail",head:h[1].trim(),content:text.slice(starts[i],starts[i+1])};
    });
  }

  function assembledRawView(r, partition){
    r = r || {};
    var ri = r.request_input || {};
    var asm = Array.isArray(ri.assembled) && ri.assembled.length ? ri.assembled : (Array.isArray(r.assembled) ? r.assembled : null);
    if(!asm || !asm.length) return null;
    if(String(r.outcome || "") === "trim" || String(r.trigger_reason || "") === "trim" || r.trim_only === true) return null;
    var isDec = String(r.outcome || "") === "decision" || String(r.trigger_reason || "") === "decision" || r.decision_only === true;
    var rows = asm.filter(function(m){ return m && typeof m === "object" && (m.role !== undefined || m.content !== undefined); });
    if(!rows.length) return null;
    var sysRows = [], histRows = [], curRows = [], boundUnknown = false;
    var hasTags = rows.some(function(m){ return typeof m.tag === "string" && m.tag; });
    if(hasTags){
      rows.forEach(function(m){
        if(m.tag === "system" || (m.role === "system" && m.tag !== "history" && m.tag !== "incoming")) sysRows.push(m);
        else if(m.tag === "history") histRows.push(m);
        else if(m.tag === "incoming") curRows.push(m);
        else curRows.push(m);
      });
    } else {
      var i = 0;
      while(i < rows.length && rows[i].role === "system"){ sysRows.push(rows[i]); i++; }
      var rest = rows.slice(i);
      if(isDec){
        curRows = rest;
      } else {
        var hb = (r.round_input && typeof r.round_input.history_bound === "number") ? r.round_input.history_bound : null;
        if(hb === null) hb = verifiedHistoryBound(r, rest, partition);
        if(hb === null){ boundUnknown = true; hb = 0; }
        var hcount = Math.max(0, Math.min(Math.floor(hb), rest.length));
        histRows = rest.slice(0, hcount);
        curRows = rest.slice(hcount);
      }
    }
    if(isDec && r.decision_wire && partition && histRows.length + curRows.length === partition.messages.length + (r.incoming_messages || []).length){
      var chat = histRows.concat(curRows);
      histRows = chat.slice(0, partition.bound);
      curRows = chat.slice(partition.bound);
    }
    var segments = partition && partition.segments || detailSegments(r);
    var split = rawDetailSplit(r,histRows,curRows,segments);
    histRows = split.history;
    var baseRows = split.base, blockRows = split.injections;
    var injectionRows = blockRows.filter(function(m){return m.kind === "injection";});
    var dynamicText = blockRows.filter(function(m){return m.kind !== "injection";})
      .map(function(m){return m.content;}).join("");
    var systemText = sysRows.map(function(m){ return rawParts(m.content); }).join("\n");
    var histChars = 0; histRows.forEach(function(m){ histChars += rawParts(m.content).length; });
    var baseChars = 0; baseRows.forEach(function(m){ baseChars += rawParts(m.content).length; });
    var injChars = 0; injectionRows.forEach(function(m){ injChars += String(m.content || "").length; });
    var dynChars = dynamicText.length;
    var sysChars = systemText.length;
    var sections = [
      {key:"system", label:"系统提示词", chars:sysChars},
      {key:"history", label:"历史消息", chars:histChars},
      {key:"incoming", label:"本轮消息", chars:baseChars},
      {key:"injection", label:"注入部分", chars:injChars + dynChars}
    ];
    return {
      systemText:systemText, systemChars:sysChars,
      historyRows:histRows, histCount:histRows.length, histChars:histChars,
      currentRows:baseRows, currentCount:baseRows.length, currentChars:baseChars,
      injectionRows:blockRows, injCount:injectionRows.length, segTotal:blockRows.length, injChars:injChars + dynChars,
      dynamicText:dynamicText, dynChars:dynChars,
      sections:sections, isDec:isDec, boundUnknown:boundUnknown
    };
  }


 var sessionsInFlight = null;
  var sessionsLightInFlight = null;
  function getContextSessions(light, signal){
    // 轻量状态拍不能挂在较慢的完整会话列表后面。
    if(light ? sessionsLightInFlight : sessionsInFlight){
      return light ? sessionsLightInFlight : sessionsInFlight;
    }
    var url = API + "/context-sessions" + (light ? "?light=1" : "");
    var p = get(url, signal ? {signal: signal} : undefined).then(function(d){
      (d.items || []).forEach(sampleStateClock);
      if(light) sessionsLightInFlight = null; else sessionsInFlight = null;
      return d;
    }, function(e){
      if(light) sessionsLightInFlight = null; else sessionsInFlight = null;
      throw e;
    });
    if(light) sessionsLightInFlight = p; else sessionsInFlight = p;
    return p;
  }
  // 用上一次的缓存先铺满页面，免得外壳重建 iframe 时整块空白。
  var overviewInFlight = null;
  function loadOverview(signal){
    if(overviewInFlight) return overviewInFlight;
    overviewInFlight = get(API + "/overview?light=1", signal ? {signal: signal} : undefined).then(function(d){ cachePut("ov", d); renderCards(d); }).catch(function(e){
      if(e && e.name === "AbortError") return;
      document.getElementById("subtitle").textContent = "读取失败：" + e.message;
    }).then(function(){ overviewInFlight = null; });
    return overviewInFlight;
  }

  var stateTimer = null;
  function paintStateNodes(map){
    var nodes = document.querySelectorAll("#ctx-list .st[data-st]");
    for(var i = 0; i < nodes.length; i++){
      var s = map[nodes[i].getAttribute("data-st")];
      var html = s ? stateTag(s) : "";
      if(nodes[i].innerHTML !== html) nodes[i].innerHTML = html;
    }
    paintStateStripes(map);
  }
  // 竖杠指示灯也每秒更一次（用户 m13708 第 2 条）：只改 class 和 title，不动 DOM 结构，
  // 不会打断滚动或悬停。判定还是 stateLvl 那一个，所以和状态文字永远同步。
  function paintStateStripes(map){
    var its = document.querySelectorAll("#ctx-list .it[data-ctx]");
    for(var j = 0; j < its.length; j++){
      var sid = its[j].getAttribute("data-ctx");
      var s = map[sid];
      if(!s) continue;
      var sp = its[j].querySelector(".stripe");
      if(!sp) continue;
      var lv = stateLvl(s);
      var cls = "stripe " + lv;
      if(sp.className !== cls) sp.className = cls;
    }
  }
  // 静默 / 休兜 的倒计时：每 1 秒只改那几颗胶囊的文字（用户 m08226 第 2 条）
  function tickEtas(){
    var list = document.querySelectorAll("#ctx-list [data-eta]");
    if(!list || !list.length) return;
    var now = Date.now() / 1000;
    for(var i = 0; i < list.length; i++){
      var el = list[i];
      var at = parseFloat(el.getAttribute("data-eta") || "0") || 0;
      var lbl = el.getAttribute("data-eta-lbl") || "";
      var txt = lbl + " " + Math.max(0, Math.round(at - now)) + "秒";
      if(el.textContent !== txt) el.textContent = txt;
    }
  }
  function stopStateTimer(){ if(stateTimer){ clearInterval(stateTimer); stateTimer = null; } }
  // 用户 m17375 第 4 条：新回复要马上出现在记录页。轻量轮询现在也带
  // rounds / last_ts，这两个值一变就说明刚来了一轮，立刻去拉记录，
  // 不用干等 5 秒那一拍（实测 4-5 秒能压到 1-2 秒）。
  var pollRoundSig = Object.create(null);
