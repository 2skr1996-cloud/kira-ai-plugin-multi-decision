  var foldedSids = (function(){
    var a = loadJSON(FOLD_KEY, []), m = {};
    (Array.isArray(a) ? a : []).forEach(function(x){ m[String(x)] = true; });
    return m;
  })();
  function saveFolded(){
    var arr = [];
    Object.keys(foldedSids).forEach(function(k){ if(foldedSids[k]) arr.push(k); });
    saveJSON(FOLD_KEY, arr);
  }
  // 群组折叠（用户 m02038 第 9 条）：分组标题最右侧一个按钮，收起后整组卡片换成
  // 一排固定大小的圆头像，头像外圈用竖条那四档颜色提示运行状态。
  var foldedGroups = (function(){
    var a = loadJSON(GRPFOLD_KEY, []), m = {};
    (Array.isArray(a) ? a : []).forEach(function(x){ m[String(x)] = true; });
    return m;
  })();
  function saveFoldedGroups(){
    var arr = [];
    Object.keys(foldedGroups).forEach(function(k){ if(foldedGroups[k]) arr.push(k); });
    saveJSON(GRPFOLD_KEY, arr);
  }

  // 触发口径的中文名（用户 m15045：概率模式触发曾被写成「攒够条数」，还挂上 n/阈值）。
  // count 之外的三档是概率掷骰/时段曲线/自适应阈值，它们没有「攒够几条」这回事。
  try{ TREND_FOLD = localStorage.getItem("mdp_trend_fold") === "1"; }catch(e){}
  // v4.83（用户 m08855）：刷新时走势图会分三次长出来（缓存里的请求 40 根 → 决策并入 150 根 →
  // 请求并入 227 根），标题「最近 N 次快照」跟着跳三次。现在趋势数据也进缓存（trendreq/trenddec），
  // 首屏直接用上次的完整趋势；缓存没有时先画骨架，等两路都回来再一次性画。
  function resumeAllMuted(){
    var list = (ctxHealth && ctxHealth.muted) || [];
    if(!list.length) return;
    var left = list.length;
    list.forEach(function(sid){
      get(API + "/overrides?sid=" + encodeURIComponent(sid)).then(function(d){
        var ov = (d && d.override) || {};
        delete ov.session_enabled;
        // 不能带 merge=1：merge 会把旧覆盖并回来，刚删掉的 session_enabled 又被加回去
        return post(API + "/overrides?sid=" + encodeURIComponent(sid) +
                    "&values=" + encodeURIComponent(JSON.stringify(ov)));
      }).catch(function(){}).then(function(){
        left -= 1;
        if(left <= 0) load();
      });
    });
  }

  // Full and light requests can finish out of order. Only live samples own the timers.
  var subagentRequest = 0, subagentSample = 0;
  var subagentRuns = Object.create(null);
  function syncSubagentRuns(items, request){
    if(request > subagentSample){
      subagentSample = request;
      subagentRuns = Object.create(null);
      items.forEach(function(s){
        if(s.subagent_running_count > 0 && s.subagent_running_since > 0){
          subagentRuns[s.sid] = {count:s.subagent_running_count, since:s.subagent_running_since};
        }
      });
    }
    ctxSessions.forEach(function(s){
      var run = subagentRuns[s.sid];
      s.subagent_running_count = run ? run.count : 0;
      s.subagent_running_since = run ? run.since : 0;
    });
  }
  function subagentTimeText(s){
    var since = Number(s.subagent_running_since);
    if(!(s.subagent_running_count > 0 && since > 0 && Number.isFinite(since))) return "";
    var seconds = Math.max(0, Math.floor(Date.now() / 1000 - since));
    return "子代理 " + (seconds ? fmtDur(seconds) : "0s");
  }
  // v20 G1：首页与记录页的请求分域管理。切会话、切子页或离页时立即中止旧请求，
  // 并取消排队的上下文预取；AbortError 在各自 catch 里静默吞掉。
  var homeAbortCtl = null, ctxAbortCtl = null;
  function newAbortController(){
    try{ return typeof AbortController === "function" ? new AbortController() : null; }
    catch(e){ return null; }
  }
  function homeSignal(){
    if(!homeAbortCtl) homeAbortCtl = newAbortController();
    return homeAbortCtl ? homeAbortCtl.signal : undefined;
  }
  function ctxSignal(){
    if(!ctxAbortCtl) ctxAbortCtl = newAbortController();
    return ctxAbortCtl ? ctxAbortCtl.signal : undefined;
  }
  function abortHomeRequests(){
    if(homeAbortCtl){ try{ homeAbortCtl.abort(); }catch(e){} homeAbortCtl = null; }
  }
  function cancelCtxPrefetch(){
    if(ctxPrefetchTimer !== null && ctxPrefetchTimer !== undefined){ clearTimeout(ctxPrefetchTimer); ctxPrefetchTimer = null; }
    ctxPrefetchChain = "";
  }
  function abortCtxRequests(){
    if(ctxAbortCtl){ try{ ctxAbortCtl.abort(); }catch(e){} ctxAbortCtl = null; }
    cancelCtxPrefetch();
  }
  function isAbortError(e){
    return !!(e && (e.name === "AbortError" || e.code === 20 || /aborted/i.test(String(e.message || ""))));
  }
  function tickSubagentTimes(){
    var text = Object.create(null), levels = Object.create(null), titles = Object.create(null);
    ctxSessions.forEach(function(s){
      text[s.sid] = subagentTimeText(s);
      if(typeof stateLvl === "function") levels[s.sid] = stateLvl(s);
      titles[s.sid] = (s.subagent_running_count > 0 && s.subagent_running_since > 0)
        ? ("子代理运行中" + (text[s.sid] ? " · " + text[s.sid] : "")) : "";
    });
    document.querySelectorAll("#ctx-list [data-subagent]").forEach(function(el){
      var value = text[el.getAttribute("data-subagent")] || "";
      if(el.textContent !== value) el.textContent = value;
    });
    document.querySelectorAll("#ctx-list .it[data-ctx]").forEach(function(el){
      var sid = el.getAttribute("data-ctx");
      var sp = el.querySelector ? el.querySelector(".stripe") : null;
      if(!sp) return;
      var lv = levels[sid];
      if(lv){
        var cls = "stripe " + lv;
        if(sp.className !== cls) sp.className = cls;
      }
      var tt = titles[sid] || "";
      if(sp.title !== tt) sp.title = tt;
    });
  }

  function renderCtxList(){
    var box = document.getElementById("ctx-list");
    if(!ctxSessions.length){ box.innerHTML = '<div class="empty">还没有上下文记录</div>'; lastListSig = ""; return; }
    var groups = { gm: [], dm: [] };
    ctxSessions.forEach(function(s){
      if(s.eff) sEff[s.sid] = s.eff;   // 上下文页自带每个会话的有效配置，直接复用
      if(s.silent_eta) sEta[s.sid] = s.silent_eta;   // 静默/休兜倒计时（用户 m08226 第 2 条）
      sFired[s.sid] = { silent: s.silent_fired_ts || 0, rest: s.rest_fired_ts || 0, hold: s.silent_hold_ts || 0 };
      sStat[s.sid] = {                  // 胶囊要的实时数字：24h 统计 + 计数器（v3.23）
        messages: s.r24_messages || 0,
        replied: s.r24_replied || 0,
        counter: s.counter || 0
      };
      (isDM(s.sid) ? groups.dm : groups.gm).push(s);
    });
    // 每 5 秒轮询一次，数据没变就别重画：一重画，用户刚滚到的位置、
    // 按下的焦点全回原点，看着就像「自己弹回去」（用户 m29158）
    // 签名里必须带上「当前选中会话」和「别名表」：切会话、改名的时候
    // ctxSessions 一个字都没变，只比数据会直接早退，active 高亮和改后的名字
    // 永远落不到 DOM（审查 bug）
    // ① 签名里剔掉 busy_seconds / last_mark_ago：这两个字段后端每秒重算，
    // 带上它们签名每 5 秒必变，整张会话表就跟着重建（滚动位置、焦点全丢）。
    // 它们的显示由 paintStateNodes / tickEtas 每秒就地刷新，不进签名不影响显示。
    var listSig = JSON.stringify([ctxSid, aliases, ctxSessions, Object.keys(foldedSids).sort(), Object.keys(foldedGroups).sort()],
      function(k, v){ return (k === "busy_seconds" || k === "last_mark_ago") ? undefined : v; });
    if(listSig === lastListSig){ tickSubagentTimes(); return; }
    lastListSig = listSig;
    var listTop = box.scrollTop;
    var html = "";
    [["gm", "群聊"], ["dm", "私聊"]].forEach(function(g){
      var arr = groups[g[0]];
      if(!arr.length) return;
      var gfold = !!foldedGroups[g[0]];
      html += "<div class='grp'><span class='gt'>" + g[1] + "（" + arr.length + "）</span>" +
              "<button class='grpb" + (gfold ? " on" : "") + "' data-grpfold='" + g[0] + "' aria-label='" +
              (gfold ? "展开这一组" : "收起这一组") + "'>" + ICON_CHEV + "</button></div>";
      // 收起后只留头像：固定 38px 圆，排不下自动换行；外圈颜色跟左边竖条同一套判定
      if(gfold){
        html += "<div class='avgrid'>" + arr.map(function(s){
          var lv = stateLvl(s);
          return "<span class='avcell " + lv + "' data-ctx='" + esc(s.sid) + "' aria-label='" +
                 esc(displayName(s.sid)) + "'>" +
                 avatarHtml(s.sid) + "</span>";
        }).join("") + "</div>";
        return;
      }
      arr.forEach(function(s){
        var on = !(s.eff && s.eff.session_enabled === false);
        // 每个胶囊自己带 data-cfg：原来整块 .cfg 都是可点区域，鼠标划过下面那一片
        // 也会跳去设置页（用户 m31156）。现在只有点中胶囊才跳。
        // cfgChips 每项带 sec（top 首行 / st 状态行）与 on（开关态），这里拆成两行摊平：
        // 首行只放模式、百分比/计数、窗口，最右边是「独立配置/全局配置」；五个两字
        // 状态标签单独一行（用户 m07864 第 3 条）。
        var cfgAll = cfgChips(s.sid);
        var chips = cfgAll.filter(function(x){
          return !(x && typeof x === "object" && x.sec === "st");
        }).map(function(x){ return ctxChipHtml(x, s.sid); }).join("");
        // v3.94（用户 m08398 图9）：带 right 的那颗（决策模式）要贴在最右边、
        // 正好落在首行那颗「全局配置」下面，所以从状态行里单拿出来放到末尾
        // （.chip.rt 的 margin-left:auto 只有在它排最后时才推得动）。
        var stAll = cfgAll.filter(function(x){
          return !!(x && typeof x === "object" && x.sec === "st");
        });
        var chipsSt = stAll.filter(function(x){ return !x.right; })
                           .map(function(x){ return ctxChipHtml(x, s.sid); }).join("");
        var chipsStR = stAll.filter(function(x){ return !!x.right; })
                            .map(function(x){ return ctxChipHtml(x, s.sid); }).join("");
        var own = !!(s.eff && s.eff.overridden);
        chips += "<i class='chip scope" + (own ? "" : " global") + "' data-cfg='" + esc(s.sid) + "'>" +
                 (own ? "独立配置" : "全局配置") + "</i>";
        var fold = !!foldedSids[s.sid];
        html += "<div class='it" + (s.sid === ctxSid ? " active" : "") + (on ? "" : " off") +
                (fold ? " fold" : "") + "' data-ctx='" + esc(s.sid) + "'>";
        // 头像和名字放同一排（用户 m31259）；头像不再单独占一列，下面两行从卡片左边开始
        html += stateStripe(s) + "<div class='nm-row'>" + avatarHtml(s.sid) + "<span class='nm'>" +
                esc(displayName(s.sid)) + "</span>" +
                "<button class='icon' data-rename='" + esc(s.sid) + "' aria-label='改个名字'>" + ICON_PENCIL + "</button>" +
                "<button class='icon danger' data-hide='" + esc(s.sid) + "' aria-label='删除会话'>" + ICON_TRASH + "</button>" +
                "<span class='swm" + (on ? " on" : "") + "' data-swm='" + esc(s.sid) +
                "' aria-label='这个会话的决策开关'></span>" +
                "<button class='icon foldb' data-foldsid='" + esc(s.sid) + "' aria-label='" +
                (fold ? "展开会话卡片" : "收起会话卡片") + "'>" + ICON_CHEV + "</button></div>";
        // 第二行只放运行状态（用户 m30428：窗口条数这类不常驻，状态要单独一行）
        // v5.00（用户 图1）：私聊卡片精简成三行——第二行「状态 + 全局配置/独立配置」，
        // 第三行放窗口/防抖/休息/静默 + 基础模式（窗口胶囊在私聊走状态行）。
        // 群聊卡片一行都不动，还是原来的「状态行 + 配置行 + 状态胶囊行」。
        var dmCard = isDM(s.sid), subT = subagentTimeText(s);
        if(!dmCard){
          html += "<div class='row2'><span class='st' data-st='" + esc(s.sid) + "'>" + stateTag(s) + "</span>" +
                  "<span class='subagent-time' data-subagent='" + esc(s.sid) + "'>" + subT + "</span></div>";
        } else if(subT){
          // 私聊平时没有这一行；只有子代理在跑时才多挂一条计时。
          html += "<div class='row2'><span class='subagent-time' data-subagent='" + esc(s.sid) + "'>" +
                  subT + "</span></div>";
        }
        // 私聊把状态塞进配置行（.cfg 是 flex，「全局配置/独立配置」自带 margin-left:auto 靠右）。
        html += "<div class='cfg'>" +
                (dmCard ? "<span class='st' data-st='" + esc(s.sid) + "'>" + stateTag(s) + "</span>" : "") +
                chips + "</div>";
        if(chipsSt || chipsStR) html += "<div class='cfg st'>" + chipsSt + chipsStR + "</div>";
        html += "</div>";
      });
    });
    box.innerHTML = html;
    if(listTop) box.scrollTop = listTop;
    tickSubagentTimes();
  }

  // 折叠只改显示，不动任何记录；重画靠 lastListSig 清空强制走一遍
  function toggleFoldSid(sid){
    sid = String(sid || "");
    if(!sid) return;
    if(foldedSids[sid]) delete foldedSids[sid]; else foldedSids[sid] = true;
    saveFolded();
    lastListSig = "";
    renderCtxList();
  }
  // 群组折叠：整组收起/展开，同样只改显示
  function toggleFoldGroup(g){
    g = String(g || "");
    if(!g) return;
    if(foldedGroups[g]) delete foldedGroups[g]; else foldedGroups[g] = true;
    saveFoldedGroups();
    lastListSig = "";
    renderCtxList();
  }

  // 每个会话一个独立开关：关掉 = 这个群/私聊插件完全不管（不计数、不进窗口、不触发）。
  // 存的是 overrides 里的 session_enabled；开回来就把这个键删掉（跟随全局默认 true）。
  function setSessionEnabled(sid, on){
    var url = API + "/overrides?sid=" + encodeURIComponent(sid);
    get(url).then(function(d){
      var ov = (d && d.override) || {};
      if(on){ delete ov.session_enabled; } else { ov.session_enabled = false; }
      return post(url + "&values=" + encodeURIComponent(JSON.stringify(ov)));
    }).then(function(){
      ctxSessions.forEach(function(s){
        if(s.sid !== sid) return;
        s.eff = s.eff || {};
        s.eff.session_enabled = !!on;
      });
      if(sEff[sid]) sEff[sid].session_enabled = !!on;
      lastHealthSig = "";
      renderCtxList();
      load();
      if(ctxWin && ctxWin.sid === sid) renderCtxWindow(ctxWin, true);
    }).catch(function(e){ mdAlert("切换失败：" + e.message); });
  }

  // 每轮结果只由该轮持久化字段判断，不从当前会话的 busy/error 推断。
  (function(){
    // ④ 走势图只在 #ctx-window 里（buildTrend 和骨架都插进这个面板）。以前挂在 document 上，
    // 整页每一次滚轮都要冒泡到 document 再走一遍 passive:false 的向上查找；挂到面板上，
    // 面板外的滚动根本不进这个 handler。面板还没建出来时退回 document，行为跟以前一样。
    /* TREND_WHEEL_BEGIN */
    // 用户 m282：滚轮一格走多远。以前每个事件固定 60px——鼠标滚得越慢、事件越密，画面反而被推得飞快；
    // 现在按 delta 的实际大小换成像素：滚多快就走多远，最慢的滚动就是最慢的位移。
    var TREND_WHEEL_PX = 0.6;
    function trendWheelStep(e, box){
      var dy = Number(e && e.deltaY) || 0, dx = Number(e && e.deltaX) || 0;
      var d = Math.abs(dy) > Math.abs(dx) ? dy : dx;
      if(!d) return 0;
      var unit = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? ((box && box.clientWidth) || 400) : 1);
      var step = d * unit * TREND_WHEEL_PX;
      if(Math.abs(step) < 1) step = d > 0 ? 1 : -1;
      return step;
    }
    /* TREND_WHEEL_END */
    var wheelRoot = document.getElementById("ctx-window") || document;
    wheelRoot.addEventListener("wheel", function(e){
      var el = e.target;
      while(el && el.nodeType === 1 && !(el.classList && el.classList.contains("trend"))) el = el.parentNode;
      if(!el || el.nodeType !== 1 || !el.classList) return;
      // v3.63（用户 m18492 图5）：鼠标在走势图上就不许滚到整页去——滚到头也只停住，不再「滚完柱子接着滚网页」。
      // 真正横向滚的是 .trend-in（.trend 只负责定位裁切线）。
      var inner = el.querySelector(".trend-in");
      if(!inner) return;
      var step = trendWheelStep(e, inner);
      if(step) inner.scrollLeft = inner.scrollLeft + step;
      e.preventDefault();
    }, { passive: false });
  })();
  function markCards(sid){
    var box = document.getElementById("ctx-window");
    if(!box) return;
    Array.prototype.forEach.call(box.querySelectorAll(".mc"), function(c, ci){
      c.setAttribute("data-ci", ci);
      markBlockBtn(c);
      Array.prototype.forEach.call(c.querySelectorAll(".more"), function(mo, mi){
        mo.setAttribute("data-mi", mi);
        if(!foldOpen[sid + ":" + ci + ":" + mi]) return;
        var holder = mo.parentNode;
        var body = holder ? holder.querySelector(".mono") : null;
        if(body) body.classList.remove("clip");
        mo.textContent = "收起";
      });
    });
    paintBlockBtns();
    fitForwardCards();
    // 用户 m12637：折没折准要量完高度才知道，而 settleFolds 以前只在 80ms 后的
    // mutation 定时器里跑 —— 那一帧已经画出去了，本来不该折的卡片会先闪一下
    // 「展开（N 字）」再消失。这里在同一个任务里量一次，浏览器还没绘制，闪不出来。
    if(typeof settleFolds === "function") settleFolds();
  }

  // 转发卡折叠：默认只露前 3 条，第 3 条只留半截，剩下的用底部渐变盖住
  //（用户 m01011 第 2 条）。高度按真实行高量出来，换主题、换字号也不会切歪；
  // 展开后不再限高，重画一次又回到折叠态。
  // v4.02（用户 m11629 图2）：快照详情里的转发卡也要折叠。以前这里只认窗口面板，
  // 详情（#ctx-rounds 里那一行）没人量高度，卡就整段铺开——一张 18 条的转发吃掉半页。
  // v4.42（用户 m24522 图5/图6）：以前只在这里量一次高度。记录详情是「先画进隐藏的 <tr>、
  // 展开后才看得见」的，量的时候 offsetTop 全是 0 → h=0 → 根本没设 maxHeight，一展开就是
  // 10 条全铺开；而 #ctx-rounds 又没接 [data-fwd] 的点击，于是「不折叠 + 点不开」一起出现。
  // 现在：量不出来就先记一笔，等它真的进视口（IntersectionObserver）再量，量准了才取消观察。
  var FWD_IO = (typeof IntersectionObserver === "function") ? new IntersectionObserver(function(es){
    es.forEach(function(en){ if(en.isIntersecting) fitOneForwardCard(en.target); });
  }, {rootMargin:"120px"}) : null;
  function fitOneForwardCard(card){
    if(!card || !card.querySelector) return;
    var body = card.querySelector(".fwd-b");
    if(!body) return;
    var its = body.querySelectorAll(".fwd-it");
      // 用户 m03014 第 1 条：转发一律可点开（图片只有展开后才显示），不再走以前
      // 「3 条以内就撤掉折叠标记」那条路。3 条以内文字本来就全露，只挂 short
      // 让底部渐变别盖住最后一行，上限放开。
      if(its.length <= FWD_HEAD_ROWS){
        card.classList.add("short");
        body.style.maxHeight = "none";
        return;
      }
      card.classList.remove("short");
      var third = its[FWD_HEAD_ROWS - 1];
      var h = (third.offsetTop - its[0].offsetTop) + Math.round(third.offsetHeight / 2);
      if(h > 0){
        body.style.maxHeight = h + "px";
        if(FWD_IO) FWD_IO.unobserve(card);
        return;
      }
      // 还在隐藏容器里：等它进视口再量（这里千万别写 maxHeight=0，否则会一直铺开）
      if(FWD_IO) FWD_IO.observe(card);
  }
  function fitForwardCards(root){
    var box = root || document.getElementById("ctx-window");
    if(!box) return;
    Array.prototype.forEach.call(box.querySelectorAll(".fwd[data-fwd]"), fitOneForwardCard);
  }

  // 转发卡的「点击查看内容」＝弹出大框（用户 m03273）。卡里只有前 3 条预览，
  // 完整条目与图片放在 <template class='fwd-full'> 里，点开时整段搬进弹层——
  // 这样图文顺序跟转发原样一致，也不会像以前那样在原地铺开、把图堆到最后。
  function ensureImgPop(){
    var box = document.getElementById("img-pop");
    if(box) return box;
    box = document.createElement("div");
    box.id = "img-pop";
    box.className = "img-pop";
    box.hidden = true;
    box.innerHTML = "<div class='ip-mask' data-imgpop='close'></div>" +
      "<div class='ip-box'><img class='ip-img' alt='图片'>" +
      "<div class='ip-note'>图片加载失败</div>" +
      "<button class='ip-x' type='button' data-imgpop='close' aria-label='关闭'>" +
        "<svg viewBox='0 0 24 24' width='13' height='13' aria-hidden='true'><path d='M6 6l12 12M18 6L6 18' " +
        "stroke='currentColor' stroke-width='2.2' stroke-linecap='round'/></svg></button></div>" +
      "<div class='ip-bar' hidden>" +
        "<button class='ip-btn' type='button' data-ipzoom='out' aria-label='缩小'>−</button>" +
        "<span class='ip-zoom'>自适应</span>" +
        "<button class='ip-btn' type='button' data-ipzoom='in' aria-label='放大'>+</button>" +
        "<span class='ip-sep'></span>" +
        "<button class='ip-btn ip-btn-t' type='button' data-ipzoom='one'>1:1</button>" +
        "<button class='ip-btn ip-btn-t' type='button' data-ipzoom='fit'>自适应</button>" +
      "</div>";
    document.body.appendChild(box);
    var im = box.querySelector(".ip-img");
    var bar = box.querySelector(".ip-bar");
    im.addEventListener("error", function(){
      im.style.display = "none";
      box.querySelector(".ip-note").style.display = "block";
      bar.hidden = true;
    });
    im.addEventListener("load", function(){
      if(!IP.pending) return;
      IP.pending = false;
      bar.hidden = false;
      ipMeasure();
      IP.zoom = 1; IP.tx = 0; IP.ty = 0;
      ipApply();
    });
    // 点大图本身也能关；放大之后不关，免得想拖动时误关
    im.addEventListener("click", function(){
      if(IP.moved){ IP.moved = false; return; }
      if(Math.abs(IP.zoom - 1) > 0.001) return;
      closeImgPop();
    });
    // 双击：放大状态回到自适应
    im.addEventListener("dblclick", function(ev){
      if(Math.abs(IP.zoom - 1) < 0.001) return;
      ev.preventDefault();
      ipReset();
    });
    // 滚轮缩放：以鼠标位置为锚点
    box.addEventListener("wheel", function(ev){
      if(box.hidden) return;
      ev.preventDefault();
      var d = ev.deltaY || 0;
      var step = Math.abs(d) < 40 ? (d > 0 ? 1 / 1.06 : 1.06) : (d > 0 ? 1 / 1.18 : 1.18);
      ipZoomAt(IP.zoom * step, ev.clientX, ev.clientY);
    }, { passive: false });
    // 放大后按住拖动平移
    box.addEventListener("mousedown", function(ev){
      if(box.hidden || ev.button !== 0) return;
      var t = ev.target;
      if(t && t.closest && (t.closest("[data-imgpop]") || t.closest(".ip-bar"))) return;
      if(Math.abs(IP.zoom - 1) < 0.001) return;
      IP.drag = { x: ev.clientX, y: ev.clientY, tx: IP.tx, ty: IP.ty };
      IP.moved = false;
      box.classList.add("dragging");
      ev.preventDefault();
    });
    box.addEventListener("click", function(ev){
      var t = ev.target;
      var zb = t && t.closest ? t.closest("[data-ipzoom]") : null;
      if(zb){
        ev.preventDefault();
        ev.stopPropagation();
        var act = zb.getAttribute("data-ipzoom");
        var cx = window.innerWidth / 2, cy = window.innerHeight / 2;
        if(act === "in") ipZoomAt(IP.zoom * 1.25, cx, cy);
        else if(act === "out") ipZoomAt(IP.zoom / 1.25, cx, cy);
        else if(act === "one") ipZoomAt(IP.one, cx, cy);
        else ipReset();
        return;
      }
      if(t && t.closest && t.closest("[data-imgpop]")) closeImgPop();
      else if(t && t.closest && (t.closest(".ip-box") || t.closest(".ip-bar"))) return;
      else closeImgPop();
    });
    return box;
  }
  document.addEventListener("mousemove", function(ev){
    if(!IP.drag) return;
    var dx = ev.clientX - IP.drag.x, dy = ev.clientY - IP.drag.y;
    if(Math.abs(dx) > 3 || Math.abs(dy) > 3) IP.moved = true;
    IP.tx = IP.drag.tx + dx;
    IP.ty = IP.drag.ty + dy;
    ipApply();
  });
  document.addEventListener("mouseup", function(){
    if(!IP.drag) return;
    IP.drag = null;
    var box = ipBox();
    if(box) box.classList.remove("dragging");
  });
  // 大图打开时的缩放快捷键：+/- 缩放、0 自适应、1 按原像素
  document.addEventListener("keydown", function(e){
    var box = ipBox();
    if(!box || box.hidden) return;
    var k = e.key;
    var cx = window.innerWidth / 2, cy = window.innerHeight / 2;
    if(k === "+" || k === "="){ e.preventDefault(); ipZoomAt(IP.zoom * 1.25, cx, cy); }
    else if(k === "-" || k === "_"){ e.preventDefault(); ipZoomAt(IP.zoom / 1.25, cx, cy); }
    else if(k === "0"){ e.preventDefault(); ipReset(); }
    else if(k === "1"){ e.preventDefault(); ipZoomAt(IP.one, cx, cy); }
  }, true);
  function openImgPop(src, title){
    if(!src) return;
    var box = ensureImgPop();
    var im = box.querySelector(".ip-img");
    var note = box.querySelector(".ip-note");
    var bar = box.querySelector(".ip-bar");
    im.style.display = "";
    note.style.display = "none";
    im.style.transform = "";
    IP.zoom = 1; IP.tx = 0; IP.ty = 0; IP.drag = null; IP.moved = false;
    IP.pending = true;
    box.classList.remove("zoomed", "dragging");
    bar.hidden = true;
    im.src = src;
    im.alt = title || "图片";
    box.hidden = false;
    document.body.classList.add("img-pop-open");
    // 图已经在缓存里时 load 不会再触发，这里补一次
    if(im.complete && im.naturalWidth){
      IP.pending = false;
      bar.hidden = false;
      ipMeasure();
      ipApply();
    }
  }
  function closeImgPop(){
    var box = document.getElementById("img-pop");
    if(!box || box.hidden) return;
    box.hidden = true;
    box.classList.remove("zoomed", "dragging");
    IP.drag = null; IP.moved = false; IP.pending = false;
    IP.zoom = 1; IP.tx = 0; IP.ty = 0;
    var im = box.querySelector(".ip-img");
    if(im){ im.style.transform = ""; im.removeAttribute("src"); }   // 关掉就把图卸掉，不留在页面上
    var bar = box.querySelector(".ip-bar");
    if(bar) bar.hidden = true;
    document.body.classList.remove("img-pop-open");
  }
  // 捕获阶段拦缩略图的点击：先于卡片自己的点击逻辑（转发弹层、拉黑等）生效
  document.addEventListener("click", function(ev){
    var t = ev.target;
    var im = t && t.closest ? t.closest("[data-img]") : null;
    if(!im) return;
    var src = im.getAttribute("data-img") || "";
    if(!src) return;
    ev.preventDefault();
    ev.stopPropagation();
    openImgPop(src, im.getAttribute("data-imgt") || "");
  }, true);
  // 键盘可达：缩略图是 role=button + tabindex=0，回车/空格等于点它
  document.addEventListener("keydown", function(ev){
    if(ev.key !== "Enter" && ev.key !== " " && ev.key !== "Spacebar") return;
    var t = ev.target;
    var im = t && t.closest ? t.closest("[data-img]") : null;
    if(!im) return;
    ev.preventDefault();
    openImgPop(im.getAttribute("data-img") || "", im.getAttribute("data-imgt") || "");
  }, true);
  // Esc：先关大图，再关转发弹层（弹层打开时不编辑输入，直接收掉，不抢别处的键盘）
  document.addEventListener("keydown", function(e){
    if(e.key !== "Escape") return;
    var ib = document.getElementById("img-pop");
    if(ib && !ib.hidden){ e.preventDefault(); closeImgPop(); return; }
    var box = document.getElementById("fwd-pop");
    if(box && !box.hidden){ e.preventDefault(); closeFwdPop(); }
  }, true);

  // ------------------------------------------------------------ 窗口拉黑短语（v3.36）
  // 用户第 13 条：鼠标移到一条消息上才出现「拉黑」，点了把整条消息塞进这个群的
  // 「不触发短语」清单——和设置页里那张表是同一份，走单群覆盖，不影响别的群。
  // 后端比对口径是「整条消息归一化后完全等于清单里的词」（decision/engine.py:1960
  // _phrase_hit + :39 _norm_phrase），所以这里的 blkNorm 必须跟 :36 的 _PHRASE_STRIP
  // 用同一套字符，不然「已拉黑」会显示不出来。
  function setView(v){
    if(v !== VIEW){
      // Detached tables may still be waiting on a response for the previous mode.
      ctxPaneCache = Object.create(null);
      ctxRoundDetails = Object.create(null);
      ctxDecisionDetails = Object.create(null);
    }
    VIEW = v;
    try{ localStorage.setItem("mdp_view", v); }catch(e){}
    paintViewSw();
    // 先把「哪些行是展开的」记下来：重画以后 DOM 全换新的
    var opened = [];
    var foldKeep = {};
    Array.prototype.forEach.call(document.querySelectorAll("#ctx-rounds tr.round-detail"), function(tr){
      if(tr.style.display !== "none") opened.push(tr.getAttribute("data-detail"));
      // 行内 ①②③④ 哪几块是摊开的，也一起记下来。记的是「第几块」而不是块名：
      // 美化档叫 sys/hist/final/trace，原文档叫 raw1~raw4，按名字跨档对不上
      var nm = tr.getAttribute("data-detail");
      var idxs = [];
     Array.prototype.forEach.call(tr.querySelectorAll("[data-foldbody]"), function(el, i){
       if(el.style.display !== "none") idxs.push(i);
     });
      // 图8：①–⑥ 现在是 <details data-context-fold>，把展开的段名也记下来。
      // 旧 data-foldbody 的记法保留，窗口/跳过卡/子代理回传那些位置不受影响。
      var openFolds = [];
      Array.prototype.forEach.call(tr.querySelectorAll("details[data-context-fold]"), function(el){
        if(el.open) openFolds.push(el.getAttribute("data-context-fold"));
      });
      if(nm && (idxs.length || openFolds.length)) foldKeep[nm] = {bodies: idxs, folds: openFolds};
    });
    restoreFolds = foldKeep;
    // 窗口块必须强制重画：renderCtxWindow 有数据指纹，数据没变就直接 return，
    // 切档位时它会认为「什么都没变」而不动，页面就留着一半旧档的卡片（用户 m33271 图3）
    // 停在窗口页才需要重画窗口；停在请求页时窗口面板本来就只有标题行（atRounds 分支输出空），
    // 重画它等于白跑一遍布局。切回窗口时 force=true 会自己重画。
    if(ctxPane === "window") grabWinAnchor();
    if(ctxWin && ctxPane === "window") renderCtxWindow(ctxWin, true);
    // v3.94（用户 m08398 图7）：决策记录和回复记录共用 #ctx-rounds 这一张表，
    // 但上面那个 renderCtxRounds 在决策页会直接 return（各画各的），于是下面那句
    // toggleRequestRow 反倒把本来就摊开的行又收了回去——切个档位，展开的详情就没了。
    // 决策页单独走一遍：整表重建（内容按新档位重画）再把它展开回去。
    if(ctxPane === "decisions"){
      renderCtxDecisions(ctxDecisions, true);
      // preserveDetails 会把老的那一行原样搬回来（还摊开着、还带着 data-loaded），
      // 所以得先统一收起来再清空——否则下面那遍 toggle 会把「已经打开的行」又关掉。
      Array.prototype.forEach.call(document.querySelectorAll("#ctx-rounds tr.round-detail"), function(tr){
        tr.style.display = "none";
        tr.removeAttribute("data-loaded");
        // v3.97（用户 m09615 第 7 条）：这里不再先写一句「加载中…」，展开时直接用
        // 内存里的记录同步重画，切档就没有那一下闪。
        tr.innerHTML = "";
      });
      Array.prototype.forEach.call(document.querySelectorAll("#ctx-rounds tr.round-row"), function(tr){
        tr.classList.remove("open");
      });
      opened.forEach(function(nm){ toggleRequestRow(nm); });
      return;
    }
    // 请求表整张重建，再按名字把刚才展开的行重新展开——比逐行 removeAttribute
    // 稳，逐行改的时候异步回调回来的顺序会把档位又搅混
    if(ctxPane === "rounds" && ctxRoundsFull) renderCtxRounds(ctxRounds);
    opened.forEach(function(nm){ toggleRequestRow(nm); });
    if(ctxPane === "window") fadeWinIn();
  }

  // 切档后给新铺进去的内容一层极短淡入，标题行不动（它是静态骨架）
  // 用户 m3394：引用补图以前每次重画都把计数清零，于是每 5 秒又白跑 3 个 200ms 的
  // /quote-lookup。改成按 id 记「下次什么时候再问」，同一分钟最多问 3 次，
  // 间隔 1.5s / 5s，第三次之后要等一分钟才重新给机会。判定与记账拆成两个纯函数，方便断言。
  var QUOTE_BACKOFF = [1500, 5000];
  function quotePicDue(k, now){
    var tried = QUOTE_PIC_TRIED[k] || 0;
    if(tried && (now - (QUOTE_PIC_LAST[k] || 0)) > 60000){
      tried = 0; QUOTE_PIC_TRIED[k] = 0; QUOTE_PIC_NEXT[k] = 0;
    }
    return tried < 3 && now >= (QUOTE_PIC_NEXT[k] || 0);
  }
  function quotePicMark(k, now){
    var n = QUOTE_PIC_TRIED[k] || 0;
    QUOTE_PIC_TRIED[k] = n + 1;
    QUOTE_PIC_LAST[k] = now;
    QUOTE_PIC_NEXT[k] = now + (QUOTE_BACKOFF[n] || 60000);
  }
  function fillQuoteMiss(root){
    // ③ root 可选：窗口重画时传 #ctx-window，只扫这一块；不传就退回整页
    // （记录详情、引用弹层这些不在窗口里的地方仍要全文档兜底）。
    // 不传 root 时 box 仍是 document.body、scope 仍是 document，跟改前逐字一致。
    var box = root || document.body;
    var scope = root || document;
    if(!box || !QUOTE_SID || quoteFarBusy) return;
    var nodes = [].slice.call(box.querySelectorAll(".quote[data-qmiss], .quote[data-qpic]"));
    var ids = [], seen = Object.create(null), sid = QUOTE_SID;
    function keyOf(n){ return String(n.getAttribute("data-qmiss") || n.getAttribute("data-qpic") || ""); }
    function replaceNode(n, k, hit){
      if(!scope.contains(n) || !n.parentNode) return false;
      // 用户 m21787 图4：后端只按 message_id 认回了图（source=media_index），没有正文/昵称。
      // 这种时候别整块替换——原节点已经按引用里那行原文画好了名字和原话，只把图补进去。
      var hitBody = hit && typeof hit.body === "string" ? hit.body.trim() : "";
      var bodyEmpty = !hit || !hitBody || !!hit.body_missing;
      if(bodyEmpty){
        var _media = hit && Array.isArray(hit.media) ? hit.media : [];
        var _th = _media.length ? thumbsHtml(_media) : "", _who = n.querySelector(".qwho");
        if(_th && _who){
          var _ph = n.querySelector(".qpic-ph");
          if(_ph) _ph.parentNode.removeChild(_ph);
          // 用户 m18902：以前只把图插在 .qwho 后面，卡里那句「合并转发 · 内容未获取」照旧留着，
          // 引用块就成了「一排图 + 内容未获取」。图既然认回来了，那张空壳卡就该换成只有图的转发卡。
          var _note = n.querySelector(".fwd .fwd-note");
          var _shell = _note && _note.closest ? _note.closest(".fwd") : null;
          if(_shell){
            _shell.outerHTML = "<div class='fwd' data-fwd='1'><div class='fwd-hd'>合并转发 · " +
              _media.length + " 张图</div><div class='fwd-b'>" + _th + "</div></div>";
          } else if(!n.querySelector(".thumbs") && !n.querySelector(".fwd")){
            // 已经有真转发卡（或已经补过图）时不再插第二排，免得同一条转发出现两遍图。
            _who.insertAdjacentHTML("afterend", _th);
          }
          n.removeAttribute("data-qpic"); n.removeAttribute("data-qmiss");
          fitForwardCards(n);
          return true;
        }
        if(_th){
          if(!n.querySelector(".thumbs") && !n.querySelector(".fwd")) n.insertAdjacentHTML("beforeend", _th);
          n.removeAttribute("data-qpic"); n.removeAttribute("data-qmiss");
          fitForwardCards(n);
          return true;
        }
        // v20 G9：/quote-lookup 的空正文（含 body_missing）绝不能覆写已有卡片或非空正文。
        // 只在原节点是占位时补昵称/时间，其余原样保留；空回查标记留着等下次恢复。
        var _whoTxt = String((hit && (hit.name || hit.who)) || "").trim();
        var _curWho = _who ? String(_who.textContent || "").trim() : "";
        if(_who && _whoTxt && (!_curWho || /^引用$|^引用了更早/.test(_curWho))){
          _who.innerHTML = esc(_whoTxt) + (hit.ts ? "<span class='dim'> · " + esc(shortTs(String(hit.ts))) + "</span>" : "");
        } else if(_who && hit && hit.ts && !_who.querySelector(".dim")){
          var _wt = shortTs(String(hit.ts));
          if(_wt && String(_who.textContent || "").indexOf(_wt) < 0)
            _who.insertAdjacentHTML("beforeend", "<span class='dim'> · " + esc(_wt) + "</span>");
        }
        return true;
      }
      var q = { id: k, text: hit.body, who: hit.name || hit.who, ts: hit.ts, display: hit.display };
      var html = quoteHtml(q, []);
      if(!html) return false;
      n.insertAdjacentHTML("beforebegin", html);
      var added = n.previousElementSibling;
      n.parentNode.removeChild(n);
      // 异步补引用替换进来的转发卡也要重新量高度，否则会整段铺开。
      if(added) fitForwardCards(added);
      return true;
    }
    nodes.forEach(function(n){
      var k = keyOf(n), cached = QUOTE_IDX[k];
      if(!displayOf(cached).known) cached = QUOTE_FAR[k];
      if(displayOf(cached).known){ replaceNode(n, k, cached); return; }
      if(k && !seen[k] && quotePicDue(k, Date.now())){ seen[k] = 1; ids.push(k); }
    });
    if(!ids.length) return;
    ids = ids.slice(0, 12);
    ids.forEach(function(k){ quotePicMark(k, Date.now()); });
    quoteFarBusy = true;
    function retry(){
      quoteFarBusy = false;
      if(QUOTE_SID === sid) setTimeout(fillQuoteMiss, 150);
    }
    fetch(API + "/quote-lookup?sid=" + encodeURIComponent(sid) +
          "&ids=" + encodeURIComponent(ids.join(",")), { cache: "no-store", signal: ctxSignal() })
      .then(function(r){ return r.ok ? r.json() : null; })
      .then(function(j){
        quoteFarBusy = false;
        if(QUOTE_SID !== sid) return;
        var items = (j && j.items) || {}, entries = Object.create(null);
        ids.forEach(function(k){
          if(!items[k]) return;
          var hit = quoteEntryOf(items[k], items[k].body);
          if(items[k] && items[k].body_missing) hit.body_missing = true;
          entries[k] = hit;
          // unknown 不固化成确定无图，下次窗口 GET 仍可重试。
          if(displayOf(hit).known) QUOTE_FAR[k] = hit;
        });
        // 查询期间 DOM 可能被轮询替换，重新找当前节点；空回查保留标记。
        [].slice.call(box.querySelectorAll(".quote[data-qmiss], .quote[data-qpic]")).forEach(function(n){
          var k = keyOf(n);
          if(entries[k]) replaceNode(n, k, entries[k]);
        });
        retry();
      }).catch(function(e){
        if(isAbortError(e)){ quoteFarBusy = false; return; }
        retry();
      });
  }
  // 排查入口：控制台 / 自动化里手动补一次引用块（正常流程由 swapWinBody 调用）
  window.__mdpQuoteRepair = fillQuoteMiss;
  // 用户 m12814：点引用块跳到被引用的那条消息。
  // 当前视图里画着就滚过去闪一下；没画着就问后端它在哪一轮快照里，打开那一轮再滚过去。
  function midNodeOf(mid){
    var box = document.getElementById("ctx-window");
    if(!box || !mid) return null;
    var nodes = box.querySelectorAll(".mc[data-mid]");
    for(var i = 0; i < nodes.length; i++){
      var ids = String(nodes[i].getAttribute("data-mid") || "").split(/\s+/);
      if(ids.indexOf(mid) >= 0) return nodes[i];
    }
    return null;
  }
  function flashMid(node){
    if(!node) return;
    try{ node.scrollIntoView({ block: "center", behavior: "smooth" }); }
    catch(e){ node.scrollIntoView(); }
    node.classList.remove("mid-flash");
    void node.offsetWidth;   // 重排一次，动画才能重放
    node.classList.add("mid-flash");
    setTimeout(function(){ node.classList.remove("mid-flash"); }, 1700);
  }
  function waitMid(mid, tries, done){
    var node = midNodeOf(mid);
    if(node || tries <= 0){ done(node); return; }
    setTimeout(function(){ waitMid(mid, tries - 1, done); }, 80);
  }
  function jumpToQuote(mid, el){
    mid = String(mid || "");
    if(!mid) return;
    var here = midNodeOf(mid);
    if(here){ flashMid(here); return; }
    if(!ctxSid) return;
    // 回查要扫几百份快照，先把引用块压暗一点，别让人以为点了没反应。
    function busy(on){ if(el && el.classList) el.classList[on ? "add" : "remove"]("qjump-busy"); }
    busy(true);
    get(API + "/quote-where?sid=" + encodeURIComponent(ctxSid) + "&mid=" + encodeURIComponent(mid))
      .then(function(d){
        if(!d || !d.ok){ busy(false); mdAlert("找不到这条引用在哪一轮快照里"); return; }
        if(!d.found){ busy(false); mdAlert("没找到这条引用在哪一轮快照里（可能已经被清理）"); return; }
        if(ctxSnap && ctxSnap.name === d.name){
          busy(false);
          mdAlert("这一轮快照里没有画出这条消息");
          return;
        }
        openRoundByName(d.name, null);
        waitMid(mid, 40, function(node){
          busy(false);
          if(node) flashMid(node);
          else mdAlert("打开了那一轮快照，但没找到这条消息");
        });
      })
      .catch(function(){ busy(false); mdAlert("查询引用位置失败，看后台日志"); });
  }
  // 一条 user 里可能拼了好几条群消息（parts 多段），图属于「那一条」自己的正文占位。
  // 被引用时要画的是「被引用那条」的图（用户 m12256），所以这里按占位顺序把媒体切回各段。
  function ublkRefresh(sid, d){
    if(!d || !d.ok || sid !== ublkSid) return;
    var changed = ublkFill(d);
    if(!ctxWin || ctxWin.sid !== sid) return;
    // The embedded list is reapplied on every render, including the quick-block redraw.
    ctxWin.ublk = {ok:true, enabled:UBLK_ON, items:Object.keys(UBLK).map(function(uid){
      return {uid:uid, mode:UBLK[uid]};
    })};
    if(changed && ctxPane === "window") renderCtxWindow(ctxWin, true);
  }
  function ublkLoad(sid){
    var now = Date.now();
    if(sid === ublkSid && (now - ublkAt) < 30000) return;
    ublkSid = sid; ublkAt = now;
    // 用户 m07715：带上 sid，后端会把「本会话已解除」的人从 items 里剔掉，窗口页跟着不折叠
    get(API + "/user-blacklist?sid=" + encodeURIComponent(sid || "")).then(function(d){
      ublkRefresh(sid, d);
    }).catch(function(){});
  }
  function ublkSet(uid, name, action){
    var sid = ublkSid;
    return post(API + "/user-blacklist?sid=" + encodeURIComponent(sid || "") +
                "&uid=" + encodeURIComponent(uid) +
                "&name=" + encodeURIComponent(name || "") +
                "&action=" + encodeURIComponent(action) + "&mode=block").then(function(d){
      ublkRefresh(sid, d);
      return d;
    });
  }
  // tools：这一段用了几次工具，紧跟在名字后面（用户 m17212 图1）。组头在整组还没读完时
  // 就得先画出来，所以调用方传 "\u0001" 占位，flush 时再换成真实次数（0 次就整块删掉）。
  function exitSnap(){
    var ry = ctxSnapReturnY;
    ctxSnapReturnY = null;
    winAnchor = null;
    ctxSnap = null;
    if(ctxWin) renderCtxWindow(ctxWin, true);
    if(ry != null) restoreWinScroll(ry);
  }

  // 右栏 #ctx-window 的标题行（sec-hd）现在是 HTML 静态骨架，重画时只换它之后的内容。
  // 别再整块 innerHTML：标题行会消失一帧，下面的内容跟着上下跳（用户 m39759 图1）。
  // 骨架万一不存在（老缓存），退回整块重建，行为跟以前一样。
  function swapWinBody(rest){
    var box = document.getElementById("ctx-window");
    if(!box) return null;
    var hd = box.querySelector(".sec-hd");
    var keepX = trendScrollX(box);
    if(!hd){
      box.innerHTML = SECHD_HTML + (rest || "");
      restoreTrendScroll(box, keepX);
      revealTrendSel(box.querySelector(".trend"));
      fillQuoteMiss(box);
      fillTweets(box);
      fillGitHub(box);
      return box;
    }
    var node = hd.nextSibling;
    while(node){ var nx = node.nextSibling; box.removeChild(node); node = nx; }
    if(rest) box.insertAdjacentHTML("beforeend", rest);
    restoreTrendScroll(box, keepX);
    revealTrendSel(box.querySelector(".trend"));
    fillQuoteMiss(box);
    fillTweets(box);
    fillGitHub(box);
    return box;
  }

  // 用户 m11091 第 8 条：滚动期间的「先别动 DOM」开关。
  // 被动监听 + 220ms 尾巴：滚轮惯性、拖动滚动条都算在内。
  function drainWinDefer(){
    deferTimer = 0;
    if(isScrolling()){ deferTimer = setTimeout(drainWinDefer, 240); return; }
    var q = deferWin;
    deferWin = null;
    if(q && q.d === ctxWin){ try{ renderCtxWindow(q.d, q.force); }catch(e){} }
  }
  window.addEventListener("scroll", function(){
    scrollingUntil = Date.now() + 220;
    if(!deferTimer) deferTimer = setTimeout(drainWinDefer, 240);
  }, { passive: true });

  // v4.01（用户 m11166 图1）：快照态里的决策注记是普通 assistant 消息——后端存的是
  // name=对当前聊天消息的决策建议、正文带「[决策记录] HH:MM」前缀，没有 decnote 标记。
  // 不认出来就会画成 bot 自己的话（名字是 bot 名、正文留着前缀、也没有注记那条样式）。
  function syncCtxPaneVisibility(){
    var windowBox = document.getElementById("ctx-window");
    var roundsBox = document.getElementById("ctx-rounds");
    var record = ctxPane !== "window";
    windowBox.classList.toggle("linked", record);
    windowBox.classList.toggle("win-off", record);
    roundsBox.classList.toggle("linked", record);
    roundsBox.style.display = record ? "" : "none";
  }

  // 用户 m11651：页签点击靠 #ctx-window 上的 onclick 委托，但 renderCtxWindow 在
  // ctxPane !== "window" 时提前返回，委托就永远挂不上——页面以「回复记录 / 决策记录」
  // 打开时三个页签全点不动。这里抽一个幂等挂载：初始化时无条件挂一次，
  // renderCtxWindow 里也走它；onclick 是覆盖赋值，先判已有绑定，避免重复挂。
  function bindWinClick(){
    var box = document.getElementById("ctx-window");
    if(!box) return;
    if(box.onclick !== winClick) box.onclick = winClick;
  }

  function decisionTimingNote(m){
    var timing = m && m.decision_timing;
    if(!timing || m.role !== "assistant" || m.toolnote) return "";
    // 用户本轮图3：快照上下文里的旧决策注记和回复也显示各自那一轮的用时。
    // 决策注记显示防抖/请求/回复；回复行只显示那一轮的回复耗时。
    var isNote = m.decnote === true;
    if(!isNote && typeof timing.reply !== "number") return "";
    var parts = [];
    function add(label, seconds){
      if(typeof seconds === "number" && Number.isFinite(seconds) && seconds >= 0){
        parts.push(label + " " + Number(seconds.toFixed(2)) + " s");
      }
    }
    if(isNote){
      add("防抖", timing.debounce);
      add("请求", timing.request);
    }
    add("回复", timing.reply);
    return parts.join(" · ");
  }

  // Observations and exclusions decorate boundaries, never count them as chat rows.
  function windowBoundaries(messages, pending, skips, observations){
    var slots = Object.create(null), seen = new Set();
    var total = messages.length + pending.length;
    function at(row){
      var i = Number(row.at);
      if(row.at == null || !Number.isInteger(i) || i < 0) i = messages.length;
      i = Math.min(i, total);
      return slots[i] || (slots[i] = {groups:[], skipped:[]});
    }
    observations.forEach(function(obs){
      if(!obs || !Array.isArray(obs.parts) || !obs.parts.length || (obs.id && seen.has(obs.id))) return;
      if(obs.id) seen.add(obs.id);
      at(obs).groups.push(obs);
    });
    if(!skips.length) return slots;
    var marked = new Set(), blocked = new Set();
    function identity(row){
      var mid = row.mid || snapshotMid(row);
      return mid ? "mid:" + mid : row.raw && typeof row.raw === "string" ? "raw:" + row.raw : "";
    }
    skips.forEach(function(row){
      if(row.reason === "blacklist") blocked.add(identity(row));
    });
    // Only a matching message ID can mark an unflagged legacy projection.
    [messages, pending].forEach(function(rows){
      rows.forEach(function(m, i){
        if(!m.skip && !blocked.size) return;
        var key = identity(m);
        if(!key) return;
        if(!m.skip && m.role !== "assistant" && !m.seg && key.indexOf("mid:") === 0 && blocked.has(key)){
          rows[i] = Object.assign({}, m, {skip:true, skip_reason:"blacklist"});
        }
        if(rows[i].skip) marked.add(key);
      });
    });
    skips.forEach(function(row){
      if(!marked.has(identity(row))) at(row).skipped.push(row);
    });
    return slots;
  }
  function windowCardRow(m){
    var raw = m.raw_original == null ? (m.content == null ? m.raw : m.content) : m.raw_original;
    if(raw == null && m.type && !m.text) raw = m;
    if(raw == null || (typeof raw === "string" && m.text != null && !m.content)) return m;
    var text = m.text;
    var fallback = (Array.isArray(raw) ? raw : [raw]).some(function(p){
      return p && p.type && String(text).indexOf("[" + p.type + "]") >= 0;
    });
    if(!text || fallback) text = contentText(raw);
    if(text === m.text && m.raw_original === raw) return m;
    return Object.assign({}, m, {text:text, raw_original:raw});
  }

  function renderCtxWindow(d, force){
    var box = document.getElementById("ctx-window");
    syncCtxPaneVisibility();
    // 记录与窗口的 bot 头像共用这个值；隐藏窗口无需投影消息、算指纹或读布局。
    if(d && d.ok) window.__BOT_QQ = String(d.bot_qq || "");
    // 用户 m13254：名单跟着窗口一起回来，首屏就折叠，不会先露一下内容。
    if(d && d.ok && d.ublk) ublkApply(d.ublk, d.sid || "");
    if(ctxPane !== "window") return;
    if(!d || !d.ok){
      swapWinBody("<div class='empty'>选一个会话</div>");
      lastWinSig = "";
      return;
    }
    var usePrettyLive = !ctxSnap && VIEW === "pretty" && (Array.isArray(d.pretty_messages) || Array.isArray(d.pretty_pending));
    var msgs = (usePrettyLive && Array.isArray(d.pretty_messages) ? d.pretty_messages : (d.messages || [])).map(windowCardRow).map(normDecNote);
    var pend = (usePrettyLive && Array.isArray(d.pretty_pending) ? d.pretty_pending : (d.pending || [])).slice();
    // 实时窗待发也带实时预处理后的原文（编号＋图片占位）；原文/对照/美化都按它显示。
    pend = pend.map(function(m){
      if(!m || m.raw_original == null) return m;
      var nr = Array.isArray(m.raw_original) ? rawParts(m.raw_original) : String(m.raw_original);
      return Object.assign({}, m, {raw: nr});
    });
    if(ctxSnap){
      msgs = (ctxSnap.messages || []).map(windowCardRow).map(normDecNote);
      pend = [];
    }
    // 引用索引按未合并的真实消息建：美化实时窗虽然渲染合并卡，引用块仍要按被引用的单条原貌显示。
    var quoteMsgs = usePrettyLive ? (d.messages || []).map(windowCardRow).map(normDecNote) : msgs;
    var quotePend = usePrettyLive ? (d.pending || []).slice() : pend;
    var fromLast = (d.source === "last_request");
    // v3.15（用户 m40335 / m40353）：热重载或重启后内存里的窗口是空的，后端会拿最近一轮
    // 请求的历史顶上（source=last_request）。那份历史只是存档——铺在面板里会跟新进来的
    // 待发消息接成一串、还画不出绿柱。所以回显态只显示新进入的消息，历史不再展开。
    var echo = fromLast && !ctxSnap;
    var live = !fromLast;   // 快照时实时窗口仍然存在，绿柱要留着
    if(echo) msgs = [];
    var owner = ctxSnap || d;
    // Only snapshots display per-request injections. Exclusions stay visible in both views.
    var observations = ctxSnap && Array.isArray(ctxSnap.observations) ? ctxSnap.observations : [];
    var skips = (ctxSnap ? (ctxSnap.skipped || []) : (usePrettyLive && Array.isArray(d.pretty_skipped) ? d.pretty_skipped : (d.skipped || []))).slice();
    skips = skips.filter(Boolean);
    if(echo) skips = skips.map(function(s){
      return Object.assign({}, s, {at:Math.max(0, Number(s.at) - (d.messages || []).length)});
    });
    // 主数字用「真实消息条数」：一条 user 里可能装着十几条群消息，
    // 只报数组长度会让 192 条显示成 20 条，用户根本看不出窗口已经爆了。
    var skipAt = windowBoundaries(msgs, pend, skips, observations);
    var realCount = typeof d.counted === "number" ? d.counted
      : (ctxSnap ? d.messages || [] : msgs).filter(function(m){ return !m.seg && !m.skip; }).length;
    if(echo) realCount = 0;
    // v3.16（用户 m40583）：「当前 N 条」只算用户侧 + 待发，bot 自己的回复不占位数。
    // 以前用 counted（含 assistant 回复），既多算了 bot 的、又漏了待发，
    // 用户对着窗口数出来的数对不上。
    var userCount = (typeof d.user_counted === "number") ? d.user_counted : realCount;
    if(echo) userCount = 0;
    // 待发也算进窗口：它们下一轮就会真的发出去，绿柱子不该因为是 0 条历史就消失
    var pendCount = (typeof d.pending_counted === "number") ? d.pending_counted : pend.filter(function(m){ return !m.skip; }).length;
    // 绿柱代表「此刻实时窗口」，看快照时它也在（只是不高亮），
    // 不然点一下柱子绿柱就没了，像窗口被清空了（用户 m29575）
    var trendCount = userCount + pendCount;
    // 「段」= messages 数组里有几项（框架把一批群消息拼成一条 user）
    var segCount = live ? (d.size || 0) : msgs.length;
    var histCount = ctxSnap
      ? Math.max(0, (typeof ctxSnap.counted === "number" ? ctxSnap.counted : msgs.filter(function(m){ return !m.seg && !m.skip; }).length))
      : realCount;
    // 快照里的 bot 条数：新记录带 user_counted，旧记录退化成数 assistant 条数
    var snapBot = ctxSnap
      ? (typeof ctxSnap.user_counted === "number"
          ? Math.max(0, histCount - Math.max(0, ctxSnap.user_counted))
          : msgs.filter(function(m){ return m.role === "assistant"; }).length)
      : 0;
    // 快照标题同样内联拆分（用户 m45753），旧记录没有 user_counted 时按 assistant 条数倒推用户数
    var snapUser = Math.max(0, histCount - snapBot);
    // 2026-12-07（用户 m00669）：待发也按普通消息显示，快照标题不再标「其中待发」。
    var snapTag = "[用户 " + snapUser + " 条 · bot " + snapBot + " 条]";
    var srcTip = ctxSnap ? " · " + fmtTime(ctxSnap.ts) + " 本轮输入及实际回复（非实时）"
               : (echo ? "" : (fromLast ? " · 取自最近一轮请求" : ""));
    var cntTip = (!ctxSnap && segCount && realCount && realCount !== segCount)
      ? "（" + segCount + " 段）" : "";
    // 指纹与当前页签无关；隐藏时不计算，切回仍可复用最后一次实际绘制的 DOM。
    // 用户本轮图3：美化档位也进指纹——在记录页换档后切回窗口，指纹相同会早退、留着旧档的注入卡。
    var sig = JSON.stringify([VIEW, segStylePref(), d.sid, d.size, d.keep, d.threshold, d.enabled,
                              (ctxDecisions[0] || {}).name || "",
                              (d.last_decision || {}).ts || 0,
                              d.counted, d.user_counted, d.pending_counted, d.source, d.last_ts, d.bot_qq,
                              msgs, pend, ctxSnap, ctxSnap ? null : [skips, d.media_aliases], UBLK_ON, UBLK], safePartValue);
    // v3.99（用户 m10577）：指纹要带上决策轮。窗口消息没变时这个函数会早返回，
    // 而决策记录是另一次请求（比窗口晚一点点到），不写进指纹就永远是「还没到」的那一版。
    var trendSig = JSON.stringify([ctxTrendReq, ctxTrendDec, ctxTrendRounds, ctxTrims,
                                   ctxDecTrend, ctxDecFolded, ctxSnapKeep, ctxSnapTotal, ctxTrimKeep]);
    // 用户 m3394：以前每次窗口 GET 都把回查计数清零，等于每 5 秒重跑 3 个 200ms 的
    // /quote-lookup。现在按 id 记「上次问的时间 + 下次再问的时间」，同一分钟最多问
    // 3 次（间隔 1.5s / 5s / 15s）；重画不再清零，图该回来时照样会回来。
    if(!force && sig === lastWinSig && trendSig === lastTrendSig){
      fillQuoteMiss(box);
      return;
    }
    // 用户 m11091 第 8 条：正在滚动就先别重画。5 秒轮询一落地就整块 innerHTML
    // 重建（70 条消息几百个节点），恰好压在滚轮/拖动滚动条那一帧上就会卡一下；
    // 数据不丢，等滚动停下再画。
    if(!force && isScrolling()){ deferWin = { d: d, force: false }; return; }
    var bodyUnchanged = !force && sig === lastWinSig;
    // 用户 m02993 图10：引用只有 id 时要回查窗口，索引跟着这批消息一起换。
    if(!bodyUnchanged) QUOTE_IDX = buildQuoteIdx(quoteMsgs, quotePend);
    var _newSid = String(d.sid || "");
    if(_newSid !== QUOTE_SID){
      // 换了会话：上一会话回查到的原话、以及「问过但没图」的记录都不能再用
      QUOTE_FAR = {};
      QUOTE_PIC_TRIED = Object.create(null);
      QUOTE_PIC_NEXT = Object.create(null);
      QUOTE_PIC_LAST = Object.create(null);
    }
    QUOTE_SID = _newSid;
    // 用户 m14026 第 4 条：记下这一版之前画进 DOM 的是哪一版，记录页那边据此判断要不要作废。
    lastWinSig = sig;
    lastTrendSig = trendSig;
    var oldScroll = box.querySelector(".scroll");
    var keepTop = oldScroll ? oldScroll.scrollTop : 0;
    // 窗口页是整页滚（.scroll 不限高）。重画时 box.innerHTML 一换，
    // 文档高度瞬间掉到 0，浏览器把 scrollY 夹成 0 —— 表现出来就是
    // 「看着看着自己弹回顶部」（用户 m29158）。重画完放回去。
    var keepWinY = window.scrollY || window.pageYOffset || 0;
    // 快照态不再用 min-height 顶高度（用户 m42220：底部会留一大片空白）。
    // 滚动位置改由 winAnchor 换算，内容短也不会被夹回顶部。
    if(box.style.minHeight) box.style.minHeight = "";
    // 标题行是静态骨架，这里只把两页切换与三档显示的选中态刷对（用户 m28965 把显示开关放在这里）
    var hd = box.querySelector(".sec-hd");
    if(hd){
      Array.prototype.forEach.call(hd.querySelectorAll("[data-pane]"), function(b){
        b.classList.toggle("on", b.getAttribute("data-pane") === ctxPane);
      });
      Array.prototype.forEach.call(hd.querySelectorAll("[data-view]"), function(b){
        b.classList.toggle("on", b.getAttribute("data-view") === VIEW);
      });
    }
    // 标题行只留「两页切换 + 三档显示」；保留条数这类信息挪到走势图标题右边（用户 m30009 图3）
    // 「当前 N 条」的口径（用户 m40583）：窗口里的用户消息 + 待发，不含 bot 自己的回复。
    // 明细放 title，鼠标悬停能对上账。
    // v3.22（用户 m42531）：窗口标题报的是「窗口里实际有多少条」——含 bot 的回复，
    // 后面标一句 [包含bot消息]；走势柱那边只数用户消息，两边口径各写各的。
    var winTotal = realCount + pendCount;
    var botCount = Math.max(0, realCount - userCount);
    // v3.23（用户 m45720 / m45753）：把口径直接摊在标题里，不靠悬停——
    // 「当前 75 条 [用户 55 条 · bot 11 条 · 待发 9 条]」。bot 条数 = 总条数 - 用户条数，
    // 与走势柱口径一致；待发为 0 时整段省掉，别写「待发 0 条」。
    var cntTag = "[用户 " + userCount + " 条 · bot " + botCount + " 条" +
                 (pendCount ? " · 待发 " + pendCount + " 条" : "") + "]";
    // 用户 m00942 第 4 条：这排文字只留「本轮快照 N 条 [用户…· bot…]」和编号，
    // 后面那串「· 历史 68 · 本轮输入 3 · 实际回复 0 · 空回复」全删——数字对不上账时
    // 反而更糊涂。编号点一下复制，方便贴到别处对账。
    var winInfo = ctxSnap ?
      "<span class='hint'>本轮快照 " + histCount + " 条 " + snapTag +
        (ctxSnap.snap_id
          ? " <span class='snap-id' data-snap-id='" + esc(ctxSnap.snap_id) + "'>" + esc(ctxSnap.snap_id) + "</span>"
          : "") +
        "</span>" + decisionStickerHtml(ctxSnap.result) :
      // 口径、来源这些都写在行内了，标题不再挂 title（用户 m45753：尽量不要用悬停）
      "<span class='hint'>" +
      (d.enabled ? "" : "窗口已关闭 · ") +
      // 待发条数统一用后端 pending_counted：pend 是前端渲染的「组」，一批群消息会并成一组，
      // 拿组数当条数会和明细里的待发数对不上账（线上实测 8 组 vs 5 条）
      (echo ? ("窗口已重置" + (pendCount ? " · 待发 " + pendCount + " 条" : ""))
            : ("保留 " + d.keep + " · 阈值 " + d.threshold + " · 当前 " + winTotal + " 条 " + cntTag)) +
      "</span>";
    var html = "";
    // v3.99（用户 m10577）：决策轮也画进走势图。它和请求轮共用一条时间轴，
    // 只是柱子颜色不同、点开看到的是那一轮的决策快照。
    var trendRows = ctxTrendRounds;
    if(ctxDecTrend.length){
      var seenName = Object.create(null);
      trendRows = [];
      ctxTrendRounds.forEach(function(r){ if(r && r.name) seenName[r.name] = 1; trendRows.push(r); });
      ctxDecTrend.forEach(function(r){
        if(!r || !r.name || seenName[r.name]) return;
        var one = {};
        for(var kk in r){ if(Object.prototype.hasOwnProperty.call(r, kk)) one[kk] = r[kk]; }
        one.outcome = "decision";
        // v4.13（用户 m18728 第 1 条）：决策轮也要吃自己 event_id 挂上的裁切。
        // 以前这里无条件清空，后端就算绑好了 trims_after 也传不到柱子上。
        if(!one.trims_after) one.trims_after = [];
        trendRows.push(one);
      });
      trendRows.sort(function(a, b){ return (Number(b.ts) || 0) - (Number(a.ts) || 0); });
    }
    var trendHtml;
    if(!ctxTrendReq || !ctxTrendDec){
      // v4.83（用户 m08855）：两路趋势数据没齐之前先画骨架，别先画一半再补两次。
      trendHtml = "<div class='trend-hd'><span>正在读取快照…</span><span class='grow'></span></div>" +
                  "<div class='trend'><div class='trend-in'></div></div>";
    } else {
      trendHtml = buildTrend(trendRows, trendCount, d.threshold || 0, ctxTrims,
                        live ? trendCount : (echo ? pendCount : 0), ctxSnap ? ctxSnap.name : "",
                        ctxSnap ? "<span class='mini snap-back' data-snap-back='1'>← 返回实时</span>" : "",
                        winInfo);
    }
    // v3.94（用户 m08398 图1）：顶上那条「最近一次判定」横幅删掉。判定记录现在是一条
    // 真的 assistant 消息，直接落在它促成的回复前面（后端 window/manager.py 的
    // _decision_slots 定的位置），顶上再挂一张卡既重复又占掉半个屏。
    var trendBox = box.querySelector("[data-ctx-trend]");
    if(bodyUnchanged && trendBox){
      var keepX = trendScrollX(trendBox);
      trendBox.innerHTML = trendHtml;
      restoreTrendScroll(trendBox, keepX);
      revealTrendSel(trendBox.querySelector(".trend"));
      restoreWinScroll(keepWinY);
      fillQuoteMiss(box);
      return;
    }
    html += "<div data-ctx-trend>" + trendHtml + "</div>";
    if(!msgs.length && !pend.length && !Object.keys(skipAt).length){
      // 空窗口一律居中一句话（用户 m40335）：刚打开群开关、热重载后还没等到新消息时，
      // 满屏历史或一句小字都显得像坏了，给个「等待新消息进入」就够。
      var why = ctxSnap ? "这一轮没带历史（群聊冷启动的第一轮就是这样），上面是本轮发出去的消息"
              : (echo ? "窗口刚被重置——热重载或重启会清空内存里的窗口。"
                      : "这个会话还没有窗口记录，开关打开后要等它下一次触发 agent。");
      swapWinBody(html + "<div class='waitbox'><div class='wbi'>◌</div>" +
        "<div class='wbt'>等待新消息进入</div>" +
        "<div class='wbs'>" + esc(why) + "<br>群里有人说话就会出现在这里，下一轮触发后转成正式上下文。</div></div>");
      bindWinClick();
      restoreWinScroll(keepWinY);
      return;
    }
    if(fromLast && !ctxSnap){
      html += "<div class='source-note' role='note'><span class='source-mark'>↶</span><span class='source-copy'>" +
        "<strong>窗口已重置" + (d.last_ts ? " · 上次请求 " + esc(fmtTime(d.last_ts)) : "") + "</strong><br>" +
        "热重载或重启后内存里的窗口清空了，这里只显示新进来的消息。下次触发后自动转成正式上下文。</span></div>";
    }
    var winPictures = rawPictures(owner.media_aliases);
    var groupHtml = function(group){ return observationHtml(group, VIEW, winPictures, owner.media_aliases); };
    var skipNo = 0;
    if(VIEW === "raw"){
      var rawTxt = "";
      var rawLastTs = "";
      var rawN = 0;
      // v3.95（用户 m09171）：编号改成按输出顺序连续排——决策注记要插进待发里，
      // 再按 msgs.length + j 算就会出现跳号。
      // 决策注记的原文一行：「[00:53][对当前聊天消息的决策建议] 判定不回（…）」
      var decRawBody = function(m){
        var b0 = String(m.raw || m.text || "").replace(/^\[决策记录\]\s*(\d{1,2}:\d{2}\s*)?/, "");
        // v4.39（用户 m20312）：注记正文现在以「[HH:MM] 」开头（跟请求原文一致）。
        // 时间拎到最前面，别变成「[对当前聊天消息的决策建议] [01:07] 判定要回」。
        var tm0 = "";
        var mt0 = b0.match(/^\[(\d{1,2}:\d{2})\]\s*/);
        if(mt0){ tm0 = mt0[1]; b0 = b0.slice(mt0[0].length); }
        // v4.65（用户 m36008）：正文里已经带了「[对当前聊天消息的决策建议]」声明，
        // 这里剥掉，名字统一由下面那段补一次。
        b0 = b0.replace(/^\[\s*(?:对当前聊天消息的决策建议|对以上聊天记录的决策建议)\s*\]\s*/, "");
        var t0 = String(m.ts || "") || tm0;
        var nm0 = String(m.name || m.who || "");
        return (t0 ? "[" + t0 + "]" : "") + (nm0 ? "[" + nm0 + "]" : "") + " " + b0;
      };
      var rawLine = function(role, body, pend, htmlBody){
        rawN++;
        rawTxt += "[" + rawN + "] " + esc(role) + (pend ? " · 待发" : "") + "\n" + rawTrimTail(htmlBody ? body : esc(body)) + "\n\n";
      };
      function flushRaw(){
        if(rawTxt) html += "<pre class='rawblk full'>" + rawTxt.replace(/\n+$/, "") + "</pre>";
        rawTxt = "";
      }
      function rawBoundary(at){
        var slot = skipAt[at];
        if(!slot) return;
        flushRaw();
        html += observationGroupsHtml(slot.groups, VIEW, winPictures, owner.media_aliases);
        slot.skipped.forEach(function(s){ html += exclusionMarkup(s, ++skipNo, VIEW); });
      }
      msgs.forEach(function(m, i){
        rawBoundary(i);
        if(m.skip || m.seg){
          flushRaw();
          html += m.skip ? exclusionMarkup(m, ++skipNo, VIEW) :
            contextSegments([contextSegmentCard(m, winPictures, owner.media_aliases)], VIEW);
          return;
        }
        var exact = rawHasExact(m);
        var body = exact ? rawExactOf(m, winPictures) : rawOf(m);
        if(m.role === "user"){
          var q0r = splitMetaAll(tidyBody(m.text || ""))[0];
          if(q0r && q0r.meta && q0r.meta.ts) rawLastTs = shortTs(q0r.meta.ts);
        }
        // bot 消息统一成「[时间] 【名字】 正文」：老记录被前缀过两次（[22:42] 【桃华】 [22:42] …），
        // 回补的消息又完全没有头（用户 m51324 图1~图3）
        // v3.97（用户 m09615 图3）：决策记录跟普通 bot 消息一个长相——时间走左边那一列，
        // 名字写进名字位，正文就是判定本身。老数据里还留着「[决策记录] HH:MM」前缀，剥掉。
        if(!exact){
          if(m.decnote) body = decRawBody(m);
          // v4.99（用户 m18435 第 2 条）：工具回调这类消息的时间由后端剥进 m.at，
          // 正文里没有 [HH:MM] 前缀，这里要认它，否则会被标成上一条用户消息的时间。
          else if(m.role === "assistant") body = botRawHead(body, m.who || m.name || "", m.at || rawLastTs);
          body = esc(body);
        } else if(m.role === "assistant" && body && !/^\[\d{1,2}:\d{2}/.test(body)
                   && isFinite(Number(m.ts)) && Number(m.ts) > 0){
          // 已发回复的 raw_original 不含时间头；原文档同样要保留每条消息的时间戳。
          body = "[" + fmtTime(Number(m.ts)).slice(6, 11) + "] " + body;
        }
        var tl = tcRawLine(m);
        if(tl) body = body ? (body + "\n" + esc(tl)) : esc(tl);
        if(!m.seg && subagentNoticeOf(m)) body = rawReturnBody(m, body, winPictures);
        rawLine(rawRowLabel(m), body, false, true);
      });
      pend.forEach(function(m, j){
        rawBoundary(msgs.length + j);
        if(m.skip){ flushRaw(); html += exclusionMarkup(m, ++skipNo, VIEW); return; }
        // 编号跟历史连着排，别另起一套「[待发] 名字 · 时间」——
        // 原文模式看的是模型会收到什么，形态得跟历史一样（用户 m27043）
        var isBot = (m.mark === "bot");
        rawLine(isBot ? "assistant" : "user", pendRaw(m) || "(空)", !isBot);
      });
      rawBoundary(msgs.length + pend.length);
      flushRaw();
    } else {
      html += "<div class='scroll'>";
      var lastTs = "";
      // 连续同一个发言人并成一块（用户 m31327 / m31526）：组头只留一份头像 + 名字，
      // 组内每条只剩「左时间 / 正文 / 右字数」。分组键是 role + 发言人，不是纯 role——
      // 一条 user 消息里常拼着好几个人，按 role 并会把不同人合成一组、名字只剩一个。
      var grpKey = null, grpRole = null, grpUid = "", grpBuf = "", grpHead = "", grpNote = "", grpTools = 0, grpBlk = "", grpOpenKey = "";
      // v3.94（用户 m08398 图2/图3）：还没有对应回复的决策记录（判定不回那种）要画在
      // 待发区之后——它判的就是那几条待发，画在前面像在事前预言。
      var flushGrp = function(){
        if(!grpBuf) return;
        // 组头在组开始时画的，那时还不知道整组用了几次工具，这里补上（0 次就把胶囊删掉）
        var ghead = grpToolsChip(grpHead, grpTools);
        // 用户 m06193：拉黑的人整组默认折叠（只留组头），点「展开」才看内容
        // 用户 m16754：快照里那条拉黑消息按「当时被拉黑」折叠，不看现在的名单。
        // 用户 m10867：折叠键按「组」算，不按 QQ 号——同一个人前后两组要能各自折。
        var blkCls = grpBlk === "reference" ? " ref-only" : grpBlk === "block"
          ? (" blk" + (UBLK_OPEN[grpOpenKey || grpUid] ? " open" : "")) : "";
        html += "<div class='mgrp " + esc(grpRole || "user") + blkCls + "'>" + ghead + grpBuf + "</div>";
        grpBuf = ""; grpHead = ""; grpTools = 0; grpUid = ""; grpBlk = ""; grpOpenKey = "";
      };
      // 用户 m17018 图2：被「文件/视频不进上下文」挡下来的消息不再单独挂在末尾，
      // 按时间插回上下文原位——虚线框 + 斜纹遮罩 + 「未进入上下文」标签，
      // 一眼能看出「这个位置本来有一条，但模型没看到」。
      // 用户 m32048 第 2 条：虚线卡按后端算好的锚点插回原位（at = 插在第几条之前）。
      // 以前按时间戳比，决策注记一进窗口时间就更晚，虚线就被挤到那次请求的最前面。
      var rows = msgs;
      var emitSkips = function(slot){
        if(!slot) return;
        flushGrp();
        grpKey = null; grpRole = null; grpUid = ""; grpOpenKey = "";
        html += observationGroupsHtml(slot.groups, VIEW, winPictures, owner.media_aliases);
        slot.skipped.forEach(function(s){
          skipNo++;
          // 黑名单跳过项与文件/视频跳过项统一：左时间+图标、中间内容名、右侧标签+展开。
          html += exclusionMarkup(Object.assign({}, s, { __skip: true }), skipNo, VIEW);
        });
        flushGrp();
      };
      rows.forEach(function(m, i){
        emitSkips(skipAt[i]);
        if(m.skip){
          flushGrp(); grpKey = null; grpRole = null;
          html += exclusionMarkup(m, ++skipNo, VIEW);
          return;
        }
        if(m.tool_media){
          var mediaRow = Object.assign({}, m, {raw_pictures:winPictures});
          if(grpRole === "tool" && grpBuf){
            grpBuf += toolMediaHtml(mediaRow, VIEW, true);
            return;
          }
          flushGrp(); grpKey = null; grpRole = null;
          html += toolMediaHtml(mediaRow, VIEW);
          return;
        }
        var rowUid = "", rowMode = "";
        if(m.role === "user"){
          var chunks = splitMetaAll(tidyBody(m.text || "")), q0 = chunks[0];
          if(q0 && q0.meta && q0.meta.ts) lastTs = shortTs(q0.meta.ts);
          if(!m.seg && chunks.length <= 1){
            rowUid = (q0 && q0.meta.uid) || uidOf(m);
            rowMode = ublkMode(rowUid, m, q0 && q0.meta);
          }
        }
        // 用户 m10400 图4：实时窗口以前不认 orig_media，动图在美化档里还是九宫格 +
        // 「（动图 · 共 N 帧…）」那句说明。跟请求快照一个口径：美化档换成聊天里原本那张图。
        var mv = VIEW === "mixed" || m.seg ? Object.assign({}, m, {raw_pictures:winPictures, media_aliases:m.media_aliases || owner.media_aliases}) : m;
        if(VIEW === "pretty" && m.display && m.display.orig_media && m.display.orig_media.length){
          var mt = stripDeriveNote(m.text || "");
          mv = Object.assign({}, m, { origMedia: true, text: mt, chars: mt.length });
        }
        var winSub = (VIEW !== "raw" && !m.seg && !m.pending && !m.skip) ? subagentNoticeOf(m) : null;
        if(winSub){
          flushGrp();
          grpKey = null; grpRole = null; grpUid = ""; grpOpenKey = "";
          html += subagentReturnCardHtml(mv, winSub, i + 1, VIEW, rawHasExact(m) ? rawExactOf(m) : winSub.raw);
          return;
        }
        // v3.94（用户 m08398 图2/图3）：决策记录已经插在它促成的回复之前（后端算的槽位），
        // 窗口末尾不再补一份。单独成组：跟上一条 bot 回复并组会把它的名字吃掉，
        // 看着就像 bot 自己说的话。
        // v4.17（用户 m19717 第 2 条）：决策注记不再单独成一张橙色卡片——它在上下文里
        // 就是一条普通 assistant 消息，页面上也照普通消息画（头像/名字/时间/字数一视同仁）。
        // 以前这里 flushGrp + 单独 mgrp.decnote，看着像另贴的一张贴纸。
        var gk = groupKeyOf(m, i);
        if(gk !== grpKey || rowMode !== grpBlk){
          flushGrp();
          grpKey = gk; grpOpenKey = "g" + i; grpRole = m.role || "user"; grpUid = rowUid; grpBlk = rowMode;
          grpNote = (VIEW === "mixed" && (m.role === "user" || m.role === "assistant") && !multiOf(m))
            ? mixNoteOf(m) : "";
          var timingNote = decisionTimingNote(m);
          if(timingNote) grpNote = timingNote + (grpNote ? " · " + grpNote : "");
          // 用户 m09986 第 3 条：插件注入段自己带标题，不画头像/昵称那一行。
          grpHead = ((m.role === "user" || m.role === "assistant") && !multiOf(m) && !m.seg)
            ? grpHeadHtml(m.role, whoOf(m), grpUid, youOf(m), grpNote, "\u0001", grpBlk, gnickOf(m), grpOpenKey) : "";
        }
        if(m.tools) grpTools += Number(m.tools) || 0;
        // v3.89（用户 m05321 第 1 条）：裁切快照里的待发要标出来——卡尾挂「待发」，
        // 整张卡换成虚线框（跟实时窗口的待发区长一个样）
        if(m.pending){
          var pCard = msgCards(mv, i + 1, VIEW, lastTs, true,
                               "<span class='chb tag pendtag'>待发</span>");
          if(grpBlk !== "reference") pCard = String(pCard).replace(/<div class='mc (user|assistant)/g,
                                          "<div class='mc pend $1");
          grpBuf += pCard;
        } else {
          grpBuf += msgCards(mv, i + 1, VIEW, lastTs, true);
        }
      });
      emitSkips(skipAt[msgs.length]);
      flushGrp();
      // v3.76（用户本轮图5）：待发区自成一组。以前第一条待发会跟上一条历史并组
      //（同一个人连着发），组头和头像都不画，屏幕上只剩「15:13 @冇似」这样一行，
      // 看着像一条没头没脑的孤儿消息。待发本来就不是历史，分开画更清楚。
      if(pend.length) grpKey = "\u0000pend";
      // v4.03（用户 m11947）：决策注记现在就是窗口本体里的一条真实消息，位置由
      // commit 那一刻决定；前端不再按旧落点把它挪进待发序列（那套锚点已经废了）。
      // 待发也接着拼：不然底部又冒出一堆独立气泡框，跟上面的色块对不上
      pend.forEach(function(m, j){
        // 无 at 锚点的跳过项已经在 rows 之后按 skipAt[msgs.length] 画过一次；
        // 待发循环 j=0 取的是同一个桶，再画就重复（实测 7 条画成 14 张）。
        if(j > 0) emitSkips(skipAt[msgs.length + j]);
        if(m.skip){
          flushGrp(); grpKey = null; grpRole = null;
          html += exclusionMarkup(m, ++skipNo, VIEW);
          return;
        }
        var prole = (m.mark === "bot") ? "assistant" : "user";
        // 待发项的 sender 是 QQ 号、name 才是昵称，组头要昵称（头像再用号）
        var pwho = String(m.name || m.sender || "");
        var puid = /^\d{4,}$/.test(String(m.sender || "")) ? String(m.sender) : "";
        var gk2 = prole + "|" + pwho + "|" + puid;
        var pendingMode = prole === "user" ? ublkMode(puid, m) : "";
        if(gk2 !== grpKey || pendingMode !== grpBlk){
          flushGrp();
          grpKey = gk2; grpOpenKey = "p" + j; grpRole = prole; grpUid = puid; grpBlk = pendingMode;
          grpHead = grpHeadHtml(prole, pwho, puid, false, "", "", grpBlk, gnickOfRaw(rawOf(m)), grpOpenKey);
        }
        grpBuf += pendCards(m, msgs.length + j + 1, VIEW, true, grpBlk);
      });
      // 没有待发时这一桶跟上面 emitSkips(skipAt[msgs.length]) 是同一个，别画两遍。
      if(pend.length) emitSkips(skipAt[msgs.length + pend.length]);
      flushGrp();
      // 用户 m17018 图2：跳过项已经按时间插回上下文原位（见上面 rows 的拼装），
      // 不再在末尾单独挂一组。
      // v3.75（用户本轮第 3 条）：这一轮请求失败时，把原因写在快照结尾。
      // 请求快照里早就有这个字段（failed + error），窗口快照以前完全看不到。
      // 只画在页面里，不进 messages，所以永远不会被拼进下一轮上下文。
      var snapErr = ctxSnap
        ? String(ctxSnap.error || (ctxSnap.failed ? "请求失败" : "") || "")
        : "";
      if(snapErr){
        html += "<div class='wfail'><b>本次请求失败</b><span>" + esc(snapErr) + "</span>" +
                "<i>只是这一轮的结论，不会进入上下文（下一轮不会看到这段）</i></div>";
      }
      (ctxSnap && ctxSnap.trimCuts || []).forEach(function(tc, ti){
        var keeps = Array.isArray(tc.smart_trim_keeps) ? tc.smart_trim_keeps : [];
        var notesRemoved = Number(tc.smart_trim_notes_removed) || 0;
        html += "<div class='sumout'><div class='so-hd'><b>本轮智能裁切" +
          (ctxSnap.trimCuts.length > 1 ? (" " + (ti + 1) + "/" + ctxSnap.trimCuts.length) : "") +
          "</b><span class='k'>裁掉 " + (Number(tc.smart_trim_removed) || 0) + " 条" +
                (notesRemoved ? (" · 旧注记 " + notesRemoved + " 条") : "") +
                "</span></div>";
        html += "<div class='so-empty'>近期原话自动保护，不计入下方的额外保留。</div>";
        html += "<div class='so-dh'>额外保留的旧原话 · " + keeps.length + " 条</div>";
        if(keeps.length){
          keeps.forEach(function(kr){
            kr = kr || {};
            var dtxt = String(kr.t || "");
            // Strip only framework prefixes; media/card markers are part of the original text.
            var dbody = dtxt;
            var _msep = dtxt.match(/\]\s*\|/);
            if(_msep && dtxt.indexOf("message_id:") >= 0){
              var sepAt = _msep.index + _msep[0].length - 1;
              var tail = dtxt.slice(sepAt);
              if(dtxt.slice(0, sepAt).indexOf("user_id:") >= 0) tail = ublkStripHint(tail);
              dbody = tail.slice(1);
            }
            dbody = dbody
              .replace(/^\s*\[\d{1,5}(?::\d{2})?\]\s*/, "")
              .replace(/^(?:\[(?:message_id|user_nickname|group_nickname|user_id|group_id|time|time_str)[^\]]*\]\s*)+/, "")
              .replace(/^\|\s*/, "")
              .replace(/^<msg [^>]*>\s*/, "")
              .replace(/^【[^】]{1,24}】\s*/, "")
              .replace(/^<text>/, "")
              .replace(/<\/text><\/msg>\s*$/, "")
              .trim() || dtxt.trim();
            var dmore = (kr.more === true) || (kr.more === undefined && dtxt.length >= 120);
            var dts = Number(kr.ts) || 0;
            var dhh = "";
            if(dts > 0){
              var dd = new Date(dts * 1000);
              dhh = ("0" + dd.getHours()).slice(-2) + ":" + ("0" + dd.getMinutes()).slice(-2);
            }
            var drole = String(kr.r || "");
            html += "<div class='sodr" + (drole ? " " + esc(drole) : "") + "'>" +
                    "<div class='sodr-hd'><span class='sodr-i'>#" + esc(String(kr.i || "")) + "</span>" +
                    (drole ? "<span class='chb tag sodr-r'>" + esc(drole) + "</span>" : "") +
                    (kr.n ? "<span class='sodr-n'>" + esc(String(kr.n)) + "</span>" : "") +
                    "<span class='grow'></span>" +
                    (dhh ? "<span class='sodr-t'>" + esc(dhh) + "</span>" : "") + "</div>" +
                    "<div class='sodr-b' title='" + esc(dtxt) + "'>" + esc(dbody) +
                    (dmore ? "<span class='sodr-m'>…</span>" : "") + "</div></div>";
          });
        } else {
          html += "<div class='so-empty'>没有额外选留旧原话</div>";
        }
        html += "</div>";
      });
      html += "</div>";
    }
    swapWinBody(html);
    winPictures.bind(box);
    bindContextFolds(box, ctxSnap ? "snapshot:" + ctxSnap.name : "live");
    bindWinClick();
    if(keepTop){
      var ns = box.querySelector(".scroll");
      if(ns) ns.scrollTop = keepTop;
    }
    markCards((d.sid || "") + (ctxSnap ? ":snapshot:" + ctxSnap.name : ""));
    // 拉黑按钮要知道「哪些已经在清单里」，切群才重拉一次（v3.36 用户第 13 条）
    loadPhraseBlock(d.sid || "");
    // 用户 m06193：用户黑名单也要知道「谁已经在名单里」
    ublkLoad(d.sid || "");
    restoreWinScroll(keepWinY);
  }

  // 展开/收起一段长正文。按钮和 .mono 是兄弟节点，从父节点里找——assistant 多段时别串到别的段
  function toggleFold(btn){
    var key = btn.getAttribute("data-fold");
    var scope = btn.closest ? btn.closest(".mc.skip, td, #ctx-window") : null;
    var body = (scope && scope.querySelector("[data-foldbody='" + key + "']")) ||
               document.querySelector("[data-foldbody='" + key + "']");
    if(!body) return;
    var hide = body.style.display !== "none";
    body.style.display = hide ? "none" : "";
    btn.textContent = hide ? "展开" : "收起";
    rememberContextFold(btn.contextKey, !hide);
    // v4.02（用户 m11629 图2）：转发卡的高度是按真实行高量的，折叠着的时候
    // offsetTop 全是 0，量不出东西；所以一展开就重量一次，卡才收得住前三行。
    if(!hide) fitForwardCards(body);
    if(!hide && typeof settleFolds === "function") settleFolds(body);
  }

  // 两页切换 + 展开全文，都挂在「当前上下文窗口」这个面板上
  async function winClick(ev){
      // 用户本轮图3：窗口快照 / 合并的「动态注入」折叠行里的注入卡，也接同一套美化换档。
      // 以前 segStyleClick 只挂在 #ctx-rounds 的 click 上，快照里点胶囊完全没反应。
      if(segStyleClick(ev)) return;
      // 用户 m06193：组头名字后面的「拉黑」/「展开·折叠」
      var blkU = ev.target && ev.target.closest ? ev.target.closest("[data-blk-uid]") : null;
    if(blkU){
      var buid = blkU.getAttribute("data-blk-uid") || "";
      var bname = blkU.getAttribute("data-blk-name") || "";
      if(!buid) return;
      var byes = await mdConfirm("把「" + (bname || buid) + "」拉黑？", {
        note: [
          "拉黑后他之后发的消息不再进入上下文（模型看不到），窗口里这一组默认折叠，点「展开」还能看。",
          "名单是全局的，所有群一起生效；已经在窗口里的历史消息不动。"
        ]
      });
      if(!byes) return;
      ublkSet(buid, bname, "add").then(function(d){
        if(!d || !d.ok){ mdAlert("拉黑失败：" + ((d && d.detail) || "未知错误")); return; }
        mdAlert("已拉黑「" + (bname || buid) + "」 · 名单现在 " + (d.count || 0) + " 人");
      }).catch(function(){ mdAlert("请求失败，看后台日志"); });
      return;
    }
    var blkE = ev.target && ev.target.closest ? ev.target.closest("[data-blk-exp]") : null;
    if(blkE){
      var euid = blkE.getAttribute("data-blk-exp") || "";
      if(!euid) return;
      if(UBLK_OPEN[euid]) delete UBLK_OPEN[euid]; else UBLK_OPEN[euid] = 1;
      if(ctxWin && ctxPane === "window") renderCtxWindow(ctxWin, true);
      return;
    }
    var pb = ev.target && ev.target.closest ? ev.target.closest("[data-pane]") : null;
    if(pb){ setCtxPane(pb.getAttribute("data-pane")); return; }
    // 用户 m1743：一条消息里几十条分享链接时，卡片默认收成前 3 张，这里接「还有 N 条分享」。
    var dyf = ev.target && ev.target.closest ? ev.target.closest("[data-dyfold]") : null;
    if(dyf){ toggleDyFold(dyf); return; }
    var more = ev.target && ev.target.closest ? ev.target.closest("[data-more]") : null;
    if(more){ toggleMore(more); return; }
    // 转发卡：点卡片任意位置弹出大框看完整条目和图，不再原地展开
    // （用户 m03273）。弹层的 ×/遮罩由弹层自己那份监听关掉——它挂在 body 下，进不到
    // 这里；这里只管「开」。（用户 m03343 第 1 条）
    var fw = ev.target && ev.target.closest ? ev.target.closest("[data-fwd]") : null;
    if(fw && !(ev.target.closest && ev.target.closest("a"))){ openFwdPop(fw); return; }
    // 用户 m12814：点引用块跳到被引用的那条消息（当前视图没有就去那一轮快照里找）。
    // 正在选文字时不跳，免得想复制引用原话却被弹走。
    var qj = ev.target && ev.target.closest ? ev.target.closest("[data-qjump]") : null;
    if(qj && !(ev.target.closest && ev.target.closest("a"))){
      var qsel = window.getSelection ? String(window.getSelection() || "") : "";
      if(!qsel){ jumpToQuote(qj.getAttribute("data-qjump") || "", qj); return; }
    }
    var fold = ev.target && ev.target.closest ? ev.target.closest("[data-fold]") : null;
    if(fold){ toggleFold(fold); return; }
    // 点绿柱 = 回到「现在」；点同一根蓝/灰柱两次 = 取消快照
    var lv = ev.target && ev.target.closest ? ev.target.closest("[data-live]") : null;
    if(lv){ ctxSnapRequest++; if(ctxSnap) exitSnap(); return; }
    var bar = ev.target && ev.target.closest ? ev.target.closest("[data-trend]") : null;
    if(bar){ openRoundByName(bar.getAttribute("data-trend"), bar); return; }
    var cr = ev.target && ev.target.closest ? ev.target.closest("[data-clear-rec]") : null;
    if(cr){ clearRecords(); return; }
    var sb = ev.target && ev.target.closest ? ev.target.closest("[data-snap-back]") : null;
    if(sb){ ctxSnapRequest++; exitSnap(); return; }
    // 用户 m00942 第 5 条：折叠柱子开关（只改画法，不动数据）。
    var tf = ev.target && ev.target.closest ? ev.target.closest("[data-trend-fold]") : null;
    if(tf){ toggleTrendFold(tf); return; }
    // 用户 m00942 第 4 条：点快照编号复制。
    var si = ev.target && ev.target.closest ? ev.target.closest("[data-snap-id]") : null;
    if(si){ copySnapId(si); return; }
    // 卡片右上角的「拉黑」（v3.36 用户第 13 条）
    var bk = ev.target && ev.target.closest ? ev.target.closest("[data-blk]") : null;
    if(bk){ toggleBlockPhrase(bk); return; }
  }

  // 清空这个会话攒下的旧记录（配置、别名、计数都保留），清完重新开始收集
  async function clearRecords(){
    if(!ctxWin || !ctxWin.sid) return;
    var sid = ctxWin.sid;
    if(!(await mdConfirm("清空 " + sid + " 的记录？\n\n会删掉：请求记录（含调用轨迹）、窗口、裁切与消息日志。\n保留：备注名、隐藏标记、单群配置、计数。\n删了不可恢复。"))) return;
    post(API + "/clear-records?sid=" + encodeURIComponent(sid)).then(function(r){
      if(!r || !r.ok){ mdAlert("清空失败：" + ((r && r.detail) || "未知错误")); return; }
      var c = r.counts || {};
      mdAlert("已清空 " + r.total + " 项\n请求 " + (c.requests || 0) +
            " · 窗口 " + (c.windows || 0) + " · 消息 " + (c.decisions || 0));
      ctxRounds = []; ctxTrendRounds = []; ctxTrims = []; ctxTrimKeep = 0; ctxSnapKeep = 0; ctxSnapTotal = 0;
      refreshCtxWindow(sid);
    }).catch(function(){ mdAlert("清空失败，看后台日志"); });
  }

  // v3.69（用户 m21003 第 5 条）：点柱子以前要等一份 130 KB 的请求记录读回来（实测 130~330ms），
  // 用户觉得「点了有点卡」。这里做三件事：①点下去立刻把选中框移过去，不等数据；
  // ②读过的轮次留在内存里（最多 24 份），再点同一根是秒开；③鼠标扫过柱子就悄悄预取，
  // 等点下去多半已经在手里了。缓存只放在页面内存里，刷新即失效，不写盘。
  // v4.9x（task-9）：鼠标扫过表格就预取，以前是每扫过一行立刻发一个 /request。后端单条
  // /request 要读原生消息库和最多 50 轮快照（实测 0.13~9.7 秒、200~500 KB），扫 6 行就是
  // 6 个重任务并发（合计 1.74 MB），把宿主线程占满 —— 5 秒/15 秒轮询和用户真正点开的那
  // 一条都被挤慢。现在只保留「1 个在途 + 最新 1 个待取」：在途期间只记住最后扫到的那行，
  // 上一个回来时若鼠标还停在它上面才取。
  var snapPrefetchHold = 0;     // 用户点开某条详情期间 >0，暂停扫行预取
  var snapPrefetchBusy = null;  // 正在预取的一行 {sid, name}
  var snapPrefetchNext = "";    // 在途期间又扫到的最后一行
  // 详情读取只在途一次，且与悬停预取共用 lib-3 的快照缓存：同一份记录无论点几次、预取
  // 是否在跑，都只发一个请求（以前悬停预取进 snapCache、点开走 roundRecCache，同一份
  // 300~500 KB 记录会被下载两遍）。
  var rowRecPending = {};
  function loadRowRecord(sid, name){
    var k = sid + "|" + name;
    var hit = snapCacheGet(sid, name);
    if(hit) return Promise.resolve({ok: true, record: hit, cached: true});
    if(rowRecPending[k]) return rowRecPending[k];
    var p = fetchRound(sid, name).then(function(d){
      if(rowRecPending[k] === p) delete rowRecPending[k];
      return d;
    }, function(e){
      if(rowRecPending[k] === p) delete rowRecPending[k];
      throw e;
    });
    rowRecPending[k] = p;
    return p;
  }
  function snapPrefetchKick(name){
    var sid = ctxSid;
    if(!sid || !name || snapPrefetchHold) return;
    if(snapCacheGet(sid, name)) return;
    if(snapPrefetchBusy){ snapPrefetchNext = name; return; }
    snapPrefetchRun({sid: sid, name: name});
  }
  function snapPrefetchRun(job){
    snapPrefetchBusy = job;
    snapPrefetchAt = Date.now();
    function done(){
      if(snapPrefetchBusy === job) snapPrefetchBusy = null;
      var nxt = snapPrefetchNext;
      snapPrefetchNext = "";
      // 只补「鼠标还停着的那一行」，扫过去的不再取。
      if(!nxt || snapPrefetchHold || nxt === job.name || nxt !== snapPrefetchLast) return;
      if(snapPrefetchTimer) clearTimeout(snapPrefetchTimer);
      snapPrefetchTimer = setTimeout(function(){
        snapPrefetchTimer = null;
        snapPrefetchKick(nxt);
      }, 60);
    }
    var p = null;
    try{ p = loadRowRecord(job.sid, job.name); }catch(e){ p = null; }
    if(p && p.then) p.then(done, done); else done();
  }
  document.addEventListener("pointerover", function(ev){
    var t = ev.target && ev.target.closest ? ev.target : null;
    if(!t || !ctxSid) return;
    // 用户 m17375 第 3 条：表格行也预取。以前只认走势图柱子，从回复记录表
    // 点进去要现等一秒多（转发图证明那一步最慢）；鼠标扫过行就先取一份。
    var b = t.closest("[data-trend]");
    var name = b ? (b.getAttribute("data-trend") || "") : "";
    if(!name){
      var tr = t.closest("tr.round-row[data-round]");
      if(tr) name = tr.getAttribute("data-round") || "";
    }
    if(!name || name === snapPrefetchLast || snapPrefetchHold) return;
    if(snapCacheGet(ctxSid, name)) return;
    snapPrefetchLast = name;
    if(snapPrefetchTimer) clearTimeout(snapPrefetchTimer);
    var wait = Math.max(20, 120 - (Date.now() - snapPrefetchAt));
    snapPrefetchTimer = setTimeout(function(){
      snapPrefetchTimer = null;
      snapPrefetchKick(name);
    }, wait);
  }, true);
  // 用户 m17375 第 3 条：列表画好后空闲预取最新两份快照。用户十有八九点的是最新那条，
  // 等鼠标扫过去再取就来不及了（一份要一秒多）。同一个「最新两份」只取一次。
  function toggleTrendFold(el){
    TREND_FOLD = !TREND_FOLD;
    try{ localStorage.setItem("mdp_trend_fold", TREND_FOLD ? "1" : "0"); }catch(e){}
    if(el) el.classList.toggle("on", TREND_FOLD);
    if(ctxWin) renderCtxWindow(ctxWin, true);
  }

  // 点柱子打开那一轮：先切到「最近请求」，再展开对应行并滚到视野里
  // 点走势图的一根柱子：看「那一轮请求时的窗口快照」，只有窗口，不带 system/轨迹/输出。
  // 用户要的是对照「当时窗口里有什么」，不是复盘整轮请求（那在「最近请求」页里）。
  function openRoundByName(name, barEl){
    if(!name || !ctxSid) return;
    var sid = ctxSid, requestId = ++ctxSnapRequest;
    // 再点一次同一根柱子 = 取消，回到实时窗口
    if(ctxSnap && ctxSnap.name === name){
      exitSnap();
      return;
    }
    // 先把选中框移过去，手指底下立刻有回应；数据回来后再整块重画
    markTrendSel(barEl);
    // 用户 m3394 图1：取这一份期间让慢定时器的三份大 JSON 先让路，别跟它抢宿主线程。
    snapPrefetchHold++;
    var snapP = fetchRound(sid, name), holdOff = function(){ if(snapPrefetchHold > 0) snapPrefetchHold--; };
    snapP.then(holdOff, holdOff);
    snapP.then(function(d){
      if(sid !== ctxSid || requestId !== ctxSnapRequest) return;
      if(!d.ok || !d.record){ mdAlert("那一轮的记录已经不存在了"); return; }
      var r = d.record;
      // 仅合并同一份快照对应的智能裁切明细。
      var trimCuts = [];
      try{
        var trimSeen = Object.create(null);
        if(r.smart_trim_result && r.smart_trim_result.smart_trim === true){
          var ownCut = r.smart_trim_result;
          trimCuts.push(ownCut);
          trimSeen[String(ownCut.ts || "") + "|" + (Number(ownCut.smart_trim_removed) || 0)] = 1;
        }
        [].concat(ctxRounds || [], ctxTrendRounds || [], ctxDecTrend || []).forEach(function(pr){
          if(!pr || pr.name !== name || !Array.isArray(pr.trims_after)) return;
          pr.trims_after.forEach(function(tc){
          if(!tc || tc.smart_trim !== true) return;
          var tk = String(tc.ts || "") + "|" + (Number(tc.smart_trim_removed) || 0);
            if(trimSeen[tk]) return;
            trimSeen[tk] = 1;
            trimCuts.push(tc);
          });
        });
      }catch(e){ trimCuts = []; }
      var snapshot = r.window_snapshot && Array.isArray(r.window_snapshot.messages) ? r.window_snapshot : r.request_snapshot;
      var hasSnapshot = snapshot && Array.isArray(snapshot.messages);
      var observed = snapshot && Array.isArray(snapshot.observations) ? snapshot.observations :
        Array.isArray(r.observations) ? r.observations : r.request_snapshot && r.request_snapshot.observations;
      // 2026-12-07（用户 m00669）：裁切快照里的待发也按普通消息显示，不再标「待发」。
      var snapIsTrim = !!r.trim_only || String(r.outcome || "") === "trim";
      var vmsgs = hasSnapshot ? snapshot.messages.map(function(m){
        var one = Object.assign({}, m);
        if(snapIsTrim) one.pending = false;
        return one;
      }) : (r.messages || []).map(function(m, i){
        var projected = snapshotDisplay(m, (r.display_messages || [])[i]);
        var dm = projected.view;
        var t = typeof dm.text === "string" ? dm.text : contentText(m.content);
        return { role: m.role || "user", text:t, raw:rawParts(m.content), raw_original:m.raw_original != null ? m.raw_original : m.content,
                 raw_note:m.raw_note || dm.raw_note, tool_media:m.tool_media || dm.tool_media,
                 media_refs:m.media_refs || dm.media_refs, media_aliases:m.media_aliases || dm.media_aliases,
                 chars:t.length, media:dm.media || m.media || [],
                 display: projected.display, mdp_reminders: projected.reminders, name: m.name || "", gnick: m.gnick || "",
                 tools: (m.tool_calls || []).length, tool_call_id: m.tool_call_id || "",
                 // v3.89（用户 m05321 第 1 条）：裁切快照里带「待发」标记的项要一眼认出
                 pending: snapIsTrim ? false : !!dm.pending,
                 // 用户 m32048 第 4 条：被拉黑的消息在快照里也是本体画虚线，
                 // 后端把标记写在投影上，这里要带过去，否则快照里看不出它没进上下文。
                 skip: !!dm.skip, skip_reason: dm.skip_reason || "",
                 blacklist_mode: dm.blacklist_mode || m.blacklist_mode || "",
                 tc: tcOf(m) };
      });
      // 群聊冷启动那一轮根本没发历史（request.messages 是空的），点柱子会看到
      // 一片空白，像是点坏了（用户 m29567）。这里拿本轮实际发出去的正文顶上。
      // 群聊冷启动那一轮根本没发历史（request.messages 是空的），点柱子会看到
      // 一片空白，像是点坏了（用户 m29567）。这里拿本轮实际发出去的正文顶上。
      // 用户 m09986 第 3 条：优先用带段名的 user_prompt_parts——以前拿整段 user_prompt
      // 按时间戳切，别的插件注入的那段会被切成一条「1249 字」的假 user 消息。
      if(!hasSnapshot && !vmsgs.length){
        var ups = Array.isArray(r.user_prompt_parts) ? r.user_prompt_parts : [];
        if(ups.length){
          vmsgs = [];
          ups.forEach(function(p){
            var nm = String((p && p.name) || "");
            var t = String((p && p.text) || "");
            if(!t) return;
            // 本轮消息那一段可能装着好几条群消息，照旧按 [HH:MM] [message_id: …] 切开
            if(!nm || nm === "message"){
              splitIncoming(t).forEach(function(one){
                vmsgs.push({ role: "user", text: one, raw: one, chars: one.length, seg: "",
                             mdp_reminders: remindersInPart(p.mdp_reminders, one, t) });
              });
              return;
            }
            if(!Array.isArray(observed)) vmsgs.push({role:"user", text:t, raw:t, chars:t.length, seg:nm,
              mdp_reminders:p.mdp_reminders});
          });
        } else if(r.user_prompt && !Array.isArray(observed)){
          vmsgs = splitIncoming(String(r.user_prompt)).map(function(t){
            return { role: "user", text: t, raw: t, chars: t.length };
          });
        }
      }
      ctxSnap = { name: name, ts: hasSnapshot ? snapshot.ts : (r.ts || 0), messages: vmsgs,
        observations: Array.isArray(observed) ? observed : [],
        media_aliases: snapshot && snapshot.media_aliases || r.media_aliases,
        counted: hasSnapshot && typeof snapshot.counted === "number" ? snapshot.counted : null,
        user_counted: hasSnapshot && typeof snapshot.user_counted === "number" ? snapshot.user_counted : null,
        size: hasSnapshot ? snapshot.size : vmsgs.length,
        sent_counted: hasSnapshot ? snapshot.sent_counted : null,
        history_counted: hasSnapshot ? snapshot.history_counted : null,
        incoming_counted: hasSnapshot ? snapshot.incoming_counted : null,
        // v3.75（用户本轮第 3 条）：失败原因要能画进窗口快照结尾，以前这个对象
        // 根本没带 error，renderCtxWindow 里那段 .wfail 永远是空的。
        error: r.error || "",
        failed: !!r.failed,
        // v3.89（用户 m05321 第 1 条）：裁切快照里有多少条是待发（标题上写出来）
        pending_n: snapIsTrim ? 0 : (Number(r.trim_pending_count || 0) || 0),
        // 用户 m32048 第 1 条：这一轮没进上下文的消息（虚线卡）也存进了快照，
        // 点柱子看那一轮时按 at 插回原位——只是不进上下文，记录还在。
        skipped: hasSnapshot && Array.isArray(snapshot.skipped) ? snapshot.skipped : (r.skipped || []),
        result: roundResult(r), legacy: !hasSnapshot,
        // 用户 m00942 第 4 条：标题上那个可点的快照编号（后端 _request_detail_head 补的）。
        snap_id: r.snap_id || "",
        trimCuts: trimCuts };
      // 记住此刻视口在面板里的相对位置：快照内容比实时窗口短，
      // 按比例换算回去，视口才不会落到不相干的地方（用户 m42220）。
      // 同时记下绝对位置，退出快照时按它原样回去。
      if(ctxSnapReturnY == null) ctxSnapReturnY = window.scrollY || 0;
      grabWinAnchor("snap");
      if(ctxPane !== "window"){
        saveCtxPane(ctxPane);
        ctxPane = "window";
        try{ localStorage.setItem("mdp_ctx_pane", "window"); }catch(e){}
      }
      // 不滚到面板顶部：点柱子只是换右栏内容，页面滚动位置要留在原处（用户 m40932）。
      // renderCtxWindow 内部已经用 keepWinY + restoreWinScroll 把整页滚动位置放回去了。
      // 用户 m30814 第 4 项：点开记录时趋势可能还没就绪；先读缓存，缺的立刻补，
      // 别让快照区停在「正在读取快照…」等 1.5 秒的预取。
      ensureCtxTrends(sid);
      renderCtxWindow(ctxWin, true);
    }).catch(function(){ if(sid === ctxSid && requestId === ctxSnapRequest) mdAlert("读取那一轮记录失败"); });
  }

  // 「实时窗口」和「最近请求」分两页：窗口页能铺满整屏，请求页保留原来的表格。
  // 左侧会话列表不动，切页只是换右栏。
  // v3.97（用户 m09615 第 6 条）：三个页签各记一份「哪几行是摊开的」，切走再切回来
  // 不用重新点（以前切一趟就整片折回去）。记的是快照名，重建表格后按名字找回。
  function reopenRows(names){
    (names || []).forEach(function(nm){
      var head = document.querySelector("#ctx-rounds tr.round-row[data-round='" + nm + "']");
      if(head && !head.classList.contains("open")) toggleRequestRow(nm);
    });
  }

  var ctxPaneCache = Object.create(null);
  var ctxPaneStamp = null;
  var ctxRoundsDirty = false;
  function noteCtxPane(pane, items){
    ctxPaneStamp = {pane: pane, sid: ctxSid, view: VIEW, items: items, keep: ctxKeep};
  }
  function resetCtxPaneCache(){
    ctxPaneCache = Object.create(null);
    ctxPaneStamp = null;
    deferWin = null;
    ctxRoundsDirty = false;
    paneOpen = {window: [], rounds: [], decisions: []};
    ctxRoundDetails = Object.create(null);
    ctxDecisionDetails = Object.create(null);
    document.getElementById("ctx-rounds").replaceChildren();
  }
  function saveCtxPane(pane){
    if(pane === "window") return;
    var box = document.getElementById("ctx-rounds");
    paneOpen[pane] = Array.prototype.map.call(box.querySelectorAll("tr.round-row.open"), function(tr){
      return tr.getAttribute("data-round");
    }).filter(Boolean);
    if(ctxPaneStamp && ctxPaneStamp.pane === pane){
      var table = box.querySelector(".tbl");
      var body = document.createDocumentFragment();
      var tableX = table ? table.scrollLeft : 0;
      while(box.firstChild) body.appendChild(box.firstChild);
      ctxPaneCache[pane] = {stamp: ctxPaneStamp, body: body, tableX: tableX};
    } else {
      box.replaceChildren();
    }
    ctxPaneStamp = null;
  }
  function restoreCtxPane(pane, items){
    var saved = ctxPaneCache[pane];
    if(!saved) return false;
    delete ctxPaneCache[pane];
    var stamp = saved.stamp;
    if(stamp.sid !== ctxSid || stamp.view !== VIEW) return false;
    var box = document.getElementById("ctx-rounds");
    box.replaceChildren(saved.body);
    ctxPaneStamp = stamp;
    // 数据变了才重建表头与行，仍可搬回同会话、同档位的已展开详情。
    if(stamp.items !== items || (pane === "rounds" && stamp.keep !== ctxKeep)){
      if(pane === "rounds") renderCtxRounds(items, true);
      else renderCtxDecisions(items, true);
      reopenRows(paneOpen[pane]);
    }
    var table = saved.tableX && box.querySelector(".tbl");
    if(table) table.scrollLeft = saved.tableX;
    return true;
  }
  function setCtxPane(v){
    if(ctxPane === v){
      if(v === "decisions") loadCtxDecisions(ctxSid);
      return;
    }
    // v20 G1：切换子页立即中止旧页在途请求并取消排队的上下文预取。
    abortCtxRequests();
    ++ctxWindowRequest; ctxWindowInFlight = null;
    ctxRoundsLoads = Object.create(null);
    ++ctxDecisionsRequest; ctxDecisionsInFlight = null; ctxDecisionsInFlightSid = "";
    ++ctxTrendRequest; ctxTrendInFlight = null; ctxTrendInFlightSid = "";
    var keepY = window.scrollY || window.pageYOffset || 0;
    saveCtxPane(ctxPane);
    ctxPane = v;
    document.querySelectorAll("#ctx-window [data-pane]").forEach(function(b){
      b.classList.toggle("on", b.getAttribute("data-pane") === v);
    });
    try{ localStorage.setItem("mdp_ctx_pane", v); }catch(e){}
    winAnchor = null;
    syncCtxPaneVisibility();
    if(v === "rounds"){
      var hydrated = hydrateCtxRounds();
      if(ctxRoundsFull){
        if(!restoreCtxPane(v, ctxRounds)){
          renderCtxRounds(ctxRounds);
          reopenRows(paneOpen.rounds);
        }
      } else {
        document.getElementById("ctx-rounds").innerHTML = "<div class='empty'>正在读取回复记录…</div>";
      }
      if(ctxSid && (!ctxRoundsFull || hydrated || ctxRoundsDirty)) loadRoundLane(ctxSid, "table");
    } else if(v === "decisions"){
      hydrateCtxDecisions();
      if(!restoreCtxPane(v, ctxDecisions)){
        renderCtxDecisions(ctxDecisions);
        reopenRows(paneOpen.decisions);
      }
      loadCtxDecisions(ctxSid);
    } else {
      hydrateCtxTrends();
      renderCtxWindow(ctxWin);
    }
    if(keepY) restoreWinScroll(keepY);
  }

  function loadCtxDecisions(sid, force){
    if(!sid) return Promise.resolve();
    if(!force && sid === ctxDecisionsSid && ctxDecisionsAt && Date.now() - ctxDecisionsAt < 15000){
      // 调用方已用内存列表画好当前页；缓存命中无需再重画一次。
      // 决策表只含显示上限内的记录，不覆盖独立的轻量趋势。
      return Promise.resolve();
    }
    if(!force && ctxDecisionsInFlight && ctxDecisionsInFlightSid === sid){
      return ctxDecisionsInFlight;
    }
    var requestId = ++ctxDecisionsRequest;
    ctxDecisionsError = "";
    if(ctxPane === "decisions" && ctxDecisionsSid !== sid) renderCtxDecisions([], true);
    var p = get(API + "/decision-rounds?sid=" + encodeURIComponent(sid) + "&limit=0&_" + Date.now(), {signal: ctxSignal()}).then(function(d){
      if(sid !== ctxSid || requestId !== ctxDecisionsRequest) return;
      var next = (d && d.items) || [];
      var changed = ctxDecisionsSid !== sid || JSON.stringify(next) !== JSON.stringify(ctxDecisions);
      if(changed) ctxDecisions = next;
      ctxDecisionsSid = sid;
      ctxDecisionsAt = Date.now();
      if(changed) cachePut("decisions", {sid: sid, items: ctxDecisions});
      ctxSnapKeep = Number(d && (d.snap_show || d.snap_keep) || 0) || ctxSnapKeep;
      ctxSnapTotal = Number(d && d.snap_total || 0) || ctxSnapTotal;
      // 趋势只由 refreshCtxWindow 的轻量结果更新，切页不缩短它。
      if(ctxPane === "decisions"){
        if(changed) renderCtxDecisions(ctxDecisions, true);
      } else if(ctxPane === "window" && ctxWin){
        renderCtxWindow(ctxWin);
      }
    }).catch(function(e){
      if(isAbortError(e)) return;
      if(sid !== ctxSid || requestId !== ctxDecisionsRequest) return;
      ctxDecisionsError = "读取决策记录失败" + (e && e.message ? "：" + e.message : "") + "，请再点一次重试。";
      // 已有列表继续保留；首次读取失败时给出重试提示，不误报没有记录。
      if(ctxPane === "decisions" && ctxDecisionsSid !== sid) renderCtxDecisions([], true);
    }).then(function(){
      if(ctxDecisionsInFlight === p){
        ctxDecisionsInFlight = null;
        ctxDecisionsInFlightSid = "";
      }
    });
    ctxDecisionsInFlight = p;
    ctxDecisionsInFlightSid = sid;
    return p;
  }

  // 2026-10-31（用户 m05138）：决策只给建议，不再用「要回／不回」下命令。
  // 失败也不再挤在窗口条数那一格，结论列直接写「决策失败」，悬停看当时的报错。
  function refreshCtxRounds(sid, full, afterChange){
    if(!sid || sid !== ctxSid) return;
    // 两路独立交付：可见的回复表无需等更长的趋势，趋势也不被列表失败拖累。
    var loads = [];
    if(full || ctxPane === "rounds") loads.push(loadRoundLane(sid, "table", afterChange));
    loads.push(loadRoundLane(sid, "trend", afterChange));
    return Promise.all(loads);
  }

  function loadRoundLane(sid, lane, afterChange){
    if(!sid || sid !== ctxSid) return;
    var active = ctxRoundsLoads[lane];
    if(active){
      // 状态已看到新记录，但当前 GET 可能拿的是旧快照；完成后补一次，不叠发。
      if(afterChange) active.again = true;
      return active.promise;
    }
    var job = {};
    var light = lane === "trend";
    var base = API + "/requests?sid=" + encodeURIComponent(sid) + "&limit=0&trim=1";
    ctxRoundsLoads[lane] = job;
    job.promise = get(base + (light ? "&light=1" : "") + "&_=" + Date.now(), {signal: ctxSignal()}).then(function(d){
      if(sid !== ctxSid || ctxRoundsLoads[lane] !== job) return;
      d = d || {};
      var items = d.items || [];
      if(light){
        var keep = Number(d.snap_show || d.snap_keep || 0) || 0;
        var total = Number(d.snap_total || 0) || 0;
        var changed = !ctxTrendReq || keep !== ctxSnapKeep || total !== ctxSnapTotal ||
          JSON.stringify(items) !== JSON.stringify(ctxTrendRounds);
        ctxSnapKeep = keep;
        ctxSnapTotal = total;
        if(changed){
          ctxTrendRounds = items;
          ctxTrendReq = true;
          if(ctxWin) renderCtxWindow(ctxWin);
          cachePut("trendreq", {version: 3, sid: sid, items: items, snapKeep: keep, snapTotal: total});
        }
        return;
      }
      // 裁切快照仍只进走势图，不占回复记录行和本页合计。
      var plain = items.filter(function(it){
        return !(String(it.outcome || "") === "trim" || it.trim_only === true);
      });
      var keepRows = Number(d.keep || 0) || 0;
      var listChanged = !ctxRoundsFull || keepRows !== ctxKeep ||
        JSON.stringify(plain) !== JSON.stringify(ctxRounds);
      ctxKeep = keepRows;
      ctxRoundsFull = true;
      if(!job.again) ctxRoundsDirty = false;
      if(listChanged){
        ctxRounds = plain;
        if(ctxPane === "rounds"){
          var box = document.getElementById("ctx-rounds");
          var scrollX = window.scrollX, scrollY = window.scrollY;
          var table = box.querySelector(".tbl"), tableX = table ? table.scrollLeft : 0;
          renderCtxRounds(plain, true);
          table = box.querySelector(".tbl");
          if(table && tableX) table.scrollLeft = tableX;
          if(scrollX || scrollY) window.scrollTo(scrollX, scrollY);
        }
        cachePut("rounds", {sid: sid, items: plain, keep: ctxKeep});
      }
    }).catch(function(){
      // 一路临时失败保留它的旧内容，不影响另一路。
    }).then(function(){
      if(ctxRoundsLoads[lane] !== job) return;
      delete ctxRoundsLoads[lane];
      if(job.again) return loadRoundLane(sid, lane);
    });
    return job.promise;
  }

  // 裁切记录只用来给走势图的柱子标橙色 + 悬停提示，不再单独成块。
  // ⑤ 走势图三件套（/windows、/decision-rounds、/requests?light=1）只为柱子服务，
  // 定时轮询降到 SLOW_MS；正文 /window 仍按 5 秒走，首屏内容不受影响。
  var SLOW_MS = 15000;
  var ctxTrendInFlight = null, ctxTrendInFlightSid = "";
  var ctxTrendRequest = 0;
  var ctxTrendAt = 0;   // 用户 m30814 第 4 项：趋势数据最近一次到手的时刻，预取据此跳过重复请求。
  function refreshCtxTrends(sid){
    if(!sid || sid !== ctxSid) return;
    // 守卫自带 sid：lib-4 的 invalidateCtxRequests 只重置 ctxWindowInFlight，
    // 不认这个新守卫，切会话后必须靠 sid 比对放行，否则会一直卡在上一轮的 promise 上。
    if(ctxTrendInFlight && ctxTrendInFlightSid === sid) return ctxTrendInFlight;
    var requestId = ++ctxTrendRequest;
    var querySid = encodeURIComponent(sid);
    function current(){ return sid === ctxSid && requestId === ctxTrendRequest; }
    var trend = Promise.all([
      get(API + "/windows?limit=0&sid=" + querySid, {signal: ctxSignal()}).catch(function(){ return null; }),
      get(API + "/decision-rounds?sid=" + querySid + "&limit=0&light=1&_" + Date.now(), {signal: ctxSignal()}).catch(function(){ return null; })
    ]).then(function(res){
      if(!current()) return;
      if(res[0] || res[1]) ctxTrendAt = Date.now();
      if(res[0]){
        ctxTrims = res[0].items || [];
        ctxTrimKeep = Number(res[0].keep || 0) || 0;
        if(!ctxSnapKeep && ctxTrimKeep) ctxSnapKeep = ctxTrimKeep;
      }
      if(res[1]){
        ctxSnapKeep = Number(res[1].snap_show || res[1].snap_keep || 0) || ctxSnapKeep;
        ctxSnapTotal = Number(res[1].snap_total || 0) || ctxSnapTotal;
        var rows = decisionTrendOf(res[1].items || []);
        var changed = !ctxTrendDec || rows.folded !== ctxDecFolded ||
          JSON.stringify(rows.items) !== JSON.stringify(ctxDecTrend);
        if(changed){
          ctxDecTrend = rows.items;
          ctxDecFolded = rows.folded;
          ctxTrendDec = true;
          cachePut("trenddec", {version: 3, sid: sid, items: ctxDecTrend, folded: ctxDecFolded});
        }
      }
      if(ctxWin) renderCtxWindow(ctxWin);
    }).catch(function(){});
    var p = trend.then(function(){
      if(ctxTrendInFlight === p){ ctxTrendInFlight = null; ctxTrendInFlightSid = ""; }
      if(!current()) return;
      if(ctxWin) cachePut("win", {sid: sid, win: ctxWin, trims: ctxTrims, trimKeep: ctxTrimKeep, snapKeep: ctxSnapKeep, snapTotal: ctxSnapTotal});
    });
    ctxTrendInFlight = p;
    ctxTrendInFlightSid = sid;
    return p;
  }

  // 用户 m30814 第 4 项：趋势的 cache-first 入口——缓存先画，缺哪一路就立刻补哪一路。
  // loadRoundLane / refreshCtxTrends 自带 in-flight 守卫，重复调用不会多发请求。
  function ensureCtxTrends(sid){
    if(!sid || sid !== ctxSid) return null;
    hydrateCtxTrends();
    var jobs = [];
    if(!ctxTrendReq) jobs.push(loadRoundLane(sid, "trend"));
    if(!ctxTrendDec) jobs.push(refreshCtxTrends(sid));
    if(!jobs.length) return null;
    return Promise.all(jobs.map(function(p){ return p && p.then ? p.catch(function(){}) : p; }));
  }
  // 正文单独一路：切会话时它先发；走势图由 refreshSelectedCtx 立刻补缺的那几路（cache-first），
  // queueCtxPrefetch 里那一步只是 1.5 秒后的兜底刷新，数据新鲜就跳过。
  function refreshCtxWinBody(sid){
    if(!sid || sid !== ctxSid) return;
    if(ctxWindowInFlight) return ctxWindowInFlight;
    var requestId = ++ctxWindowRequest;
    var querySid = encodeURIComponent(sid);
    function current(){ return sid === ctxSid && requestId === ctxWindowRequest; }
    var win = get(API + "/window?sid=" + querySid, {signal: ctxSignal()}).then(function(d){
      if(!current() || !d) return;
      ctxWin = d;
      if(d.plugin_titles) rememberPluginTitles(d.plugin_titles);
      renderCtxWindow(d);
    }).catch(function(){});
    var p = win.then(function(){
      if(!current()) return;
      ctxWindowInFlight = null;
      if(ctxWin) cachePut("win", {sid: sid, win: ctxWin, trims: ctxTrims, trimKeep: ctxTrimKeep, snapKeep: ctxSnapKeep, snapTotal: ctxSnapTotal});
    });
    ctxWindowInFlight = p;
    return p;
  }
  // 事件驱动（清摘要、清记录）仍要一次全刷，保持原来的语义。
  function refreshCtxWindow(sid){
    if(!sid || sid !== ctxSid) return;
    return Promise.all([refreshCtxWinBody(sid), refreshCtxTrends(sid)]);
  }

  function openCtx(sid){
    // 用户 m30814 第 9 项：已经在这个群组时再点一次只保证选中，不重建右栏、不重发请求。
    // 首屏第一次打开（ctxSid 为空）和切到别的群组仍然照常加载。
    if(sid && sid === ctxSid && ((ctxWin && ctxWin.ok) || ctxWindowInFlight)) return;
    abortCtxRequests();
    invalidateCtxRequests();
    ctxSid = sid;
    lastWinSig = "";
    lastTrendSig = "";
    ctxRounds = [];
    ctxTrendRounds = [];
    ctxKeep = 0;
    ctxRoundPage = 0;
    ctxDecisionPage = 0;
    ctxTrims = []; ctxTrimKeep = 0;
    ctxWin = null;
    ctxSnap = null;
    ++ctxSnapRequest;
    renderCtxList();
    paintCtxPaneFromCache();
    if(ctxPane !== "window") swapWinBody("");
    // 用户 m30814 第 4 项：趋势缓存已经由 paintCtxPaneFromCache 先画上；缺的两路立刻发，
    // 不再等 1.5 秒的预取（以前「正在读取快照…」要停 1.5 秒 + 请求时间）。
    // 预取仍按 1.5 秒串行跑，趋势那一步看到数据新鲜就跳过，不会重复请求。
    refreshSelectedCtx(sid);
    queueCtxPrefetch(sid);
  }

  // 用户 m53816：子代理流程那条记录点开后只有它自己的过程。
  // 用户 m135：说明段删掉；第二行改成标题+小标签；过程改成按轮次的紧凑时间线；
  // 「最终回复」改叫「结果」。
  function flowSidText(sid){
    var s = String(sid || "");
    if(!s) return "";
    return s.length > 8 ? "…" + s.slice(-6) : s;
  }
  function flowRoundGroups(steps){
    var rounds = [], cur = null, pendingUser = "", taskSeen = false;
    (steps || []).forEach(function(st){
      st = st || {};
      var role = String(st.role || "");
      var text = String(st.text || "");
      if(role === "user"){
        if(!taskSeen){ taskSeen = true; return; }
        pendingUser = text;
        return;
      }
      if(role === "assistant"){
        cur = { user: pendingUser, reasoning: String(st.reasoning || ""), text: text,
                calls: Array.isArray(st.tool_calls) ? st.tool_calls : [], results: [] };
        pendingUser = "";
        rounds.push(cur);
        return;
      }
      if(role === "tool"){
        if(!cur){
          cur = { user: pendingUser, reasoning: "", text: "", calls: [], results: [] };
          pendingUser = "";
          rounds.push(cur);
        }
        cur.results.push({ name: String(st.name || ""), content: text });
      }
    });
    if(pendingUser){
      rounds.push({ user: pendingUser, reasoning: "", text: "", calls: [], results: [] });
    }
    return rounds;
  }
  function flowRoundUsage(rows, idx, total){
    if(!Array.isArray(rows) || !total || rows.length !== total) return null;
    var u = rows[idx];
    return (u && typeof u === "object") ? u : null;
  }
  // 用户本轮：子代理每轮工具耗时——优先读精确 tool_ms；历史记录没有时按本步模型结束到
  // 下一步请求开始（或本步收尾 timestamp）的间隔估算，标「≈」提醒。
  function flowRoundToolMs(rd, rows, idx, total){
    if(!rd || !((rd.calls || []).length)) return null;
    var u = flowRoundUsage(rows, idx, total);
    if(!u) return null;
    if(u.tool_ms !== undefined && u.tool_ms !== null && isFinite(Number(u.tool_ms))){
      return { ms: Math.max(0, Number(u.tool_ms)), est: false };
    }
    var rs = Number(u.request_start), rt = Number(u.response_time_ms) || 0;
    if(!rs || !isFinite(rs)) return null;
    var endMs = rs * 1000 + rt;
    var nxt = (Array.isArray(rows) && idx + 1 < rows.length) ? rows[idx + 1] : null;
    var nxtRs = nxt ? Number(nxt.request_start) : 0;
    if(nxtRs && isFinite(nxtRs) && nxtRs * 1000 >= endMs){
      return { ms: nxtRs * 1000 - endMs, est: true };
    }
    var ts = Number(u.timestamp);
    if(ts && isFinite(ts)){
      return { ms: Math.max(0, ts * 1000 - endMs), est: true };
    }
    return null;
  }
  function flowTaskChips(f, rounds, rows){
    var calls = 0;
    (rounds || []).forEach(function(rd){ calls += (rd.calls || []).length; });
    var elapsed = Number(f.elapsed_ms) || 0;
    var h = "<span class='tk'>" + (rounds || []).length + " 步</span>" +
            "<span class='tk'>工具 " + calls + " 次</span>" +
            "<span class='tk'>流水线总耗时 " + (elapsed ? (elapsed / 1000).toFixed(1) + " 秒" : "—") + "</span>";
    var usage = f.usage || {};
    // 用户本轮图8：有真实用量时不再加「≈」；只有时间窗估算出的值才保留估算标记。
    var approx = usage.estimated ? "≈" : "";
    var modelMs = 0;
    if(Array.isArray(rows) && rows.length === (rounds || []).length){
      rows.forEach(function(u){ modelMs += Number(u.response_time_ms) || 0; });
    }else{
      modelMs = Number(usage.response_ms) || 0;
    }
    h += "<span class='tk'>模型调用 " + (modelMs ? approx + Number((modelMs / 1000).toFixed(2)) + " 秒" : "—") + "</span>";
    if(calls > 0 && Array.isArray(rows) && rows.length === (rounds || []).length){
      var toolSum = 0, toolAny = false, toolEst = false;
      (rounds || []).forEach(function(rd, idx){
        var tm = flowRoundToolMs(rd, rows, idx, rounds.length);
        if(tm){ toolSum += tm.ms; toolAny = true; if(tm.est) toolEst = true; }
      });
      if(toolAny){
        h += "<span class='tk'>工具耗时 " + (toolEst ? "≈" : "") + (toolSum / 1000).toFixed(2) + " 秒</span>";
      }
    }
    var tin = Number(usage.input_tokens) || 0, tout = Number(usage.output_tokens) || 0;
    h += "<span class='tk'>输入 " + (tin || tout ? approx + tokText(tin) + " · 输出 " + approx + tokText(tout) : "— · 输出 —") + "</span>";
    var cache = (usage.cache_hit === null || usage.cache_hit === undefined) ? null : Number(usage.cache_hit);
    h += "<span class='tk'>缓存命中 " + (cache === null ? "—" : approx + cache.toFixed(1) + "%") + "</span>";
    return h;
  }
  function flowRoundChips(rd, u, estimated, toolInfo){
    var approx = estimated ? "≈" : "";
    var h = "<span class='tk'>工具 " + ((rd.calls || []).length) + " 次</span>";
    if(u){
      var ms = Number(u.response_time_ms) || 0;
      h += "<span class='tk'>模型调用 " + (ms ? approx + Number((ms / 1000).toFixed(2)) + " 秒" : "—") + "</span>";
      if(toolInfo){
        h += "<span class='tk'>工具耗时 " + (toolInfo.est ? "≈" : "") + (toolInfo.ms / 1000).toFixed(2) + " 秒</span>";
      }
      var cin = Number(u.input_tokens) || 0, cout = Number(u.output_tokens) || 0;
      h += "<span class='tk'>输入 " + (cin || cout ? approx + tokText(cin) + " · 输出 " + approx + tokText(cout) : "— · 输出 —") + "</span>";
      var cached = (u.cached_tokens === null || u.cached_tokens === undefined) ? null : Number(u.cached_tokens);
      h += "<span class='tk'>缓存命中 " + (cached !== null && cin > 0 ? approx + (cached * 100 / cin).toFixed(1) + "%" : "—") + "</span>";
    }else{
      h += "<span class='tk'>模型调用 —</span><span class='tk'>输入 — · 输出 —</span><span class='tk'>缓存命中 —</span>";
    }
    return h;
  }
  function flowRoundBody(rd, f){
    var h = "";
    if(rd.user) h += "<div class='lbl'>补充指令</div><div class='think task-blk'>" + esc(rd.user) + "</div>";
    var thought = compactThought(rd.reasoning);
    if(thought) h += "<div class='lbl'>思考</div><div class='think'>" + esc(thought) + "</div>";
    if(rd.calls.length) h += "<div class='lbl'>调用工具</div>" + traceCallHtml(rd.calls);
    if(rd.results.length){
      h += "<div class='lbl'>工具返回</div>";
      rd.results.forEach(function(r){ h += traceResultHtml({ name: r.name, content: r.content }); });
    }
    // 用户 m13960 图12：输出正文的空行也压掉，只改显示。
    if(rd.text) h += "<div class='lbl'>输出</div><div class='think out-blk'>" + esc(String(rd.text).replace(/\r\n?/g, "\n").replace(/\n{2,}/g, "\n")) + "</div>";
    if(f){
      if(f.error) h += "<div class='lbl'>错误</div><div class='think'>" + esc(String(f.error)) + "</div>";
      var res = String(f.result || "");
      if(res && res !== rd.text) h += "<div class='lbl'>结果</div><div class='think out-blk'>" + esc(res.replace(/\r\n?/g, "\n").replace(/\n{2,}/g, "\n")) + "</div>";
    }
    return h || "<div class='dim'>（这一轮没有可展开的内容）</div>";
  }
  function flowDetailHtml(r){
    var f = r.subagent_flow || {};
    var steps = Array.isArray(f.steps) ? f.steps : [];
    var rounds = flowRoundGroups(steps);
    var total = rounds.length;
    var rows = (f.usage && Array.isArray(f.usage.rows)) ? f.usage.rows : [];
    var usageEstimated = !!(f.usage && f.usage.estimated);
    var usageNote = (rows.length === total && total > 0)
      ? (usageEstimated
          ? "模型调用、输入输出、缓存命中按宿主子代理用量时间窗估算，数值前标「≈」"
          : "模型调用、输入输出、缓存命中按子代理调用顺序对应真实用量")
      : "这条记录没有逐轮用量";
    var task = "";
    for(var i = 0; i < steps.length; i++){
      if(String(steps[i].role || "") === "user" && String(steps[i].text || "").trim()){
        task = String(steps[i].text);
        break;
      }
    }
    var fStatus = String(f.status || "");
    var fCls = (fStatus === "done" || fStatus === "completed") ? "ok" :
               ((fStatus === "error" || fStatus === "failed") ? "bad" : "neutral");
    var h = "<div class='flow-tl'>";
    h += "<div class='flow-node flow-task'>" +
         "<div class='flow-task-hd'>" +
         "<span class='flow-title'>" + esc(f.title || "子代理") + "</span>" +
         "<span class='tag " + fCls + "'>" + esc(flowStatusText(fStatus)) + "</span>" +
         (f.sid ? "<span class='tag neutral flow-sid' title='" + esc(String(f.sid)) + "'>" +
                  esc(flowSidText(f.sid)) + "</span>" : "") +
         "<span class='flow-chips' title='" + esc(usageNote) + "'>" + flowTaskChips(f, rounds, rows) + "</span>" +
         "</div>" +
         (task ? "<div class='flow-task-bd'><div class='think task-blk'>" + esc(task) + "</div></div>" : "") +
         "</div>";
    if(total){
      rounds.forEach(function(rd, idx){
      var isLast = idx === total - 1;
      var u = flowRoundUsage(rows, idx, total);
      var toolInfo = flowRoundToolMs(rd, rows, idx, total);
      var key = "flowr" + (idx + 1);
      h += "<div class='flow-node flow-rd'>" +
           "<div class='flow-rd-hd'>" +
           "<span class='mini' data-fold='" + key + "'>展开</span>" +
           "<span class='flow-rd-no'>" + (isLast ? "最后一轮" : "第 " + (idx + 1) + " 轮") + "</span>" +
           "<span class='flow-chips' title='" + esc(usageNote) + "'>" + flowRoundChips(rd, u, usageEstimated, toolInfo) + "</span>" +
           "</div>" +
             "<div class='flow-rd-bd' data-foldbody='" + key + "' style='display:none'>" +
             flowRoundBody(rd, isLast ? f : null) + "</div></div>";
      });
    }else{
      h += "<div class='hint'>（宿主没有提供过程，只留结果）</div>";
    }
    return h + "</div>";
  }

  function toggleRequestRow(name){
    var rows = document.querySelectorAll("#ctx-rounds tr");
    var target = null, head = null;
    for(var i = 0; i < rows.length; i++){
      var d = rows[i].getAttribute("data-detail");
      if(d === name){ target = rows[i]; }
      if(rows[i].getAttribute("data-round") === name){ head = rows[i]; }
    }
    if(!target || !head) return;
    // 决策表与回复记录现在都是 14 列（v4.84 加「渠道 / 模型」、v4.85 加「回复内容」、v4.88 渠道独立成列、用户 m06215 加「推理强度」），详情单元格的 colspan 跟着这张表走
    var cspan = target.getAttribute("data-cspan") || 9;
    var open = target.style.display !== "none";
    target.style.display = open ? "none" : "";
    head.classList.toggle("open", !open);
    if(open) return;
    if(target.getAttribute("data-loaded")) return;
    // 详情渲染整段收进 paint()：缓存命中时同步画，没命中才发请求
    var paint = function(d){
      if(!d.ok){ target.innerHTML = "<td colspan='" + cspan + "'><div class='hint'>记录不存在</div></td>"; return; }
      var r = d.record || {};
      // 用户 m53816：子代理流程是独立的一条记录，详情只画它自己的过程——任务、
      // 工具调用、工具结果、最终回复。它不是一次请求，没有 ②/③/④，也没有轨迹。
      if(String(r.kind || "") === "subagent_flow" || String(r.outcome || "") === "subagent"){
        target.innerHTML = "<td colspan='" + cspan + "'>" + flowDetailHtml(r) + "</td>";
        target.setAttribute("data-loaded", "1");
        restoreRowFolds(target, name);
        if(typeof settleFolds === "function") settleFolds(target);
        return;
      }
      var errs = r.system_prompt_errors || [];
      // v3.90（用户 m05623 第 2 条）：裁切快照是一次「顺手把旧历史裁掉」的记录，
      // 它没有 system、没有本轮消息、也没有 agent 轨迹。三档都只留 ② 历史消息，
      // 其余段连同它们的空占位一起不画（否则 ① 会留一大片空白）。
      var isTrimSnap = String(r.outcome || "") === "trim" || String(r.trigger_reason || "") === "trim" || r.trim_only === true;
      // v3.91（用户 m05749）：决策快照只有「决策提示词 + 它读到的聊天记录」两段，
      // 没有本轮消息、也没有 agent 轨迹（那一轮可能压根没回）。
      var isDecSnap = String(r.outcome || "") === "decision" || String(r.trigger_reason || "") === "decision" || r.decision_only === true;
      if(isDecSnap && r.decision_trace && (!r.trace || !r.trace.steps || !r.trace.steps.length)){
        r = Object.assign({},r,{trace:r.decision_trace});
      }
      var h = "";
      // 这一轮上下文的构成：system / 历史 / 本轮消息 / 被挪走的动态段
      var partition = snapshotPartition(r);
      var secs = partition.sections;
      var actualRaw = assembledRawView(r, partition);
      var pictures = rawPictures(r.media_aliases);
      if(isDecSnap) actualRaw = decisionSnapshotView(r, partition, actualRaw);
      var compare = VIEW === "mixed" && actualRaw;
      var sameCurrent = actualRaw && actualRaw.currentCount === partition.currentMsgCount;
      var summaryDecision = isDecSnap && actualRaw && actualRaw.summaryOnly;
      var snapshotDecision = isDecSnap && actualRaw && actualRaw.snapshotRows;
      var sourceTitle = snapshotDecision ? "决策记录 · 按快照分条（未保存逐条组装原文）" :
        summaryDecision ? "决策记录 · 聊天汇总（未保存逐条组装原文）" :
        r.decision_verified ? "决策请求 · 聊天逐条指纹已核实" :
        (actualRaw ? "实际发送组装消息" : "本地快照消息投影");
      var inlineNote = isDecSnap ? decisionImageNote(actualRaw, pictures) : "";
      if(actualRaw) secs = actualRaw.sections;
      // v17：只有确实带模型请求工具定义的记录才加这一段；裁切/子代理流程/旧记录保持原样。
     var toolSec = !isTrimSnap && r.kind !== "subagent_flow" ? recordToolUsageSection(r) : null;
      if(toolSec) secs = [toolSec].concat(secs);
      if(secs.length){
        var tot = 0;
        if(!tot){ secs.forEach(function(s){ tot += (s.chars || 0); }); }
        if(tot > 0){
          // v3.94（用户 m08398 图6）：决策快照的四段是「决策提示词 / 聊天历史 / 本轮消息 / 动态段」，
          // 不是真发出去的一轮上下文，标题得说实话。
          h += "<div class='hint'>" + sourceTitle +
               "：共 " + tot + " 字符（按原始内容字符数占比；非服务商缓存实测）</div>";
          h += "<div class='stack'>";
         secs.forEach(function(s, i){
           if(!s.chars) return;
            h += "<span class='" + recordSecColorClass(s, i) + "' style='width:" + (s.chars / tot * 100).toFixed(2) +
                "%'></span>";
         });
         h += "</div><div class='lg'>";
         secs.forEach(function(s, i){
            h += "<span class='k'><i class='" + recordSecColorClass(s, i) + "'></i>" + esc(s.label) + " " + s.chars +
                " · " + (s.chars / tot * 100).toFixed(1) + "%</span>";
         });
          h += "</div>";
        }
      }
     if(!isTrimSnap){
       settleRecordTrim(d, name, isDecSnap);
        // v5.00（用户 图6）：记录详情里「智能裁切：未要求（回复/决策）」那一行撤掉，
        // 裁切判定照旧跑（settleRecordTrim 还会刷新列表里的裁切标签），只是详情不再写这行。
      }
      // Exclusions stay separate from the numbered request sections.
      var skipRows = Array.isArray(r.skipped_view) ? r.skipped_view.slice()
        : (Array.isArray(r.skipped) ? r.skipped : []);
      if(Array.isArray(r.skipped_view) && Array.isArray(r.skipped)){
        r.skipped.forEach(function(s){
          if(!s || s.reason !== "blacklist") return;
          if(!skipRows.some(function(row){ return s.mid ? row.mid === s.mid : row.raw === s.raw && row.ts === s.ts; })) skipRows.push(s);
        });
      }
      // 图8：「未进入上下文 N 条」整块挪到 ①–⑥ 全部记录段之后（置底），两种分支最后统一追加。
      var skipHtml = "";
      if(skipRows.length){
        // G6（v25）：底部只留纯文本标题，不再套卡片/气泡条；跳过条目放进专用容器统一对齐标题。
        skipHtml = "<div class='record-skip-head'><b class='record-sec-title'>未进入上下文 " + skipRows.length + " 条</b></div><div class='record-skip-list'>";
        skipRows.forEach(function(s, i){ skipHtml += exclusionMarkup(s, i + 1, VIEW); });
        skipHtml += "</div>";
      }
      // 占比、标题统一取本次 canonical 投影，不依赖旧 sections / total_chars。
      var SEC = {};
      secs.forEach(function(s){ if(s && s.key) SEC[s.key] = Number(s.chars) || 0; });
      function secNum(key, fallback){ return SEC[key] === undefined ? fallback : SEC[key]; }
      // messages 是唯一顺序/索引源；旧 history_messages 不参与分界。
      var boundX = partition.bound;
    var currentOriginHint = recordOriginHint(actualRaw);
      if(summaryDecision) currentOriginHint = "聊天汇总，非逐条组装原文";
      if(snapshotDecision) currentOriginHint = "按当轮快照分条，非逐条组装原文";
      // 详情这条路的记录没走列表的 _mark_cache_reported，但轨迹 totals 里带着 cache_reported；
      // 上游没回报时三档都写「上游未报」，别让 ④ 的 chip 还写「缓存命中 0%」。
      var _unrep = !!(r.cache_unreported || (r.trace && r.trace.totals && r.trace.totals.cache_reported === false));
      if(!actualRaw && !isTrimSnap) h += "<div class='hint'>未保存实际组装，以下为本地快照消息投影。</div>";
      var hasSplit = (typeof r.system_static === "string");

      var stat = "", reloc = "", pos = {};
      var statNames = hasSplit ? (r.system_static_names || []) : (r.system_prompt_names || []);
      var relocNames = hasSplit ? (r.system_relocated_names || []) : [];
      if(hasSplit){
        stat = r.system_static || "";
        reloc = partition.relocated;
        pos = r.prompt_positions || {};
     } else {
       stat = r.system_prompt || "";
     }
      // 图8：① 工具定义常驻第一行（裁切快照与子代理流程除外），不再在顶部单列「请求工具定义」。
      if(!isTrimSnap) h += recordToolDefinitionsHtml(r, VIEW);
     if(VIEW === "raw"){
        // 原文档也要跟美化/对照同构：5 个折叠块 + 顶部占比条，只有内容不一样
        // （用户 m33271 图4）。内容仍是模型收到的那串原文，不加任何装饰性分段
        // 标题；编号跨段连续，和美化档的 ①②③④⑤ 一一对得上。
        // 注意这里必须用 += ：占比条是上面拼好的，用 = 会把它整个吞掉。
        var allMsgs = partition.messages;
        var rh = actualRaw ? actualRaw.historyRows : allMsgs.slice(0, boundX);
        // 用户 m26535：② 的字符数按「真正画出来的那几条」加起来算。以前用的是请求里存的
        // 历史字符总数，边界一挪（37 → 32 条）它还挂在旧数上，标题就成了「32 条 · 4016 字符」。
        var charsRh = partition.historyChars;
        if(actualRaw) charsRh = actualRaw.histChars;
        if(!isTrimSnap){
        // v3.90（用户 m05623 第 2 条）：裁切快照没有 system，这一块只留一片空白，整段不画。
          h += rawBlock("sec:sys", recordSeqTitle("sys", true, false),
                        recordSeqSystemSub(secNum("system", stat.length), statNames.length),
                        actualRaw ? (actualRaw.systemText || "（这一轮没有 system 内容）") : (stat || "（这一轮没有 system 内容）"), "");
        }
        var histRaw = "";
        // ② 按轮次归属；本地连续前缀仅独立提示，不是服务商 token 缓存实测。
        var preLenRaw = partition.prefixKnown ? partition.prefixLen : -1;
        var hitsRaw = Math.max(0,Math.min(boundX,preLenRaw)), coldRaw = boundX-hitsRaw;
        if(actualRaw){ hitsRaw = Math.max(0,Math.min(actualRaw.histCount, preLenRaw)); coldRaw = actualRaw.histCount - hitsRaw; }
        var n = 0;
        rh.forEach(function(m, i){
          // 用户 m03413 图3：摘要已经单独挪去 ② 那一段，历史消息里只画真正的聊天消息
          // （否则同一条摘要会画两遍，历史条数也会多算）。
          // v4.33：原来这里按 f 位把消息搬去 ③，② 会被搬空；现在一条都不搬。
          n += 1;
          // v4.27（用户 m22596）：原文模式只放原文，不再插「-- 下面 N 条不命中缓存 --」
          // 这种说明行；命中/未命中看 ② 的标题就够。
          if(actualRaw || rawHasExact(m) || m.content != null){
            histRaw += detailRawMessage(m, n, pictures);
            return;
          }
          var rbody = rawContent(m.content);
          if(!actualRaw && m.role === "assistant"){
            // v4.01（用户 m11166 图1/图2）：决策注记的原文要写成
            // 「[HH:MM][对当前聊天消息的决策建议] 判定不回（理由）」，
            // 不能顶着 bot 的名字、正文还留着「[决策记录] HH:MM」这一截。
            // v4.27（用户 m22571）：原文里不许顶 bot 的名字，认得出是注记就用它的固定名。
            var nm9 = noteNameOf(m);
            var mm9 = String(rbody).match(/^\s*\[决策记录\]\s*(\d{1,2}:\d{2})?\s*/);
            if(mm9 || nm9 === DEC_NOTE_NAME){
              rbody = botRawHead(mm9 ? String(rbody).slice(mm9[0].length) : rbody,
                                 DEC_NOTE_NAME, (mm9 && mm9[1]) || "");
            } else {
              rbody = botRawHead(rbody, nm9, "");
            }
          }
          rbody = rawTrimTail(rbody);
          histRaw += rawMessageHtml(Object.assign({},m,{content:rbody}), n, pictures);
        });
        // v3.93（用户 m07570 图7）：决策快照的 ③ 改叫「聊天历史」，④ 才是本轮输入。
        h += rawBlock("sec:hist", recordSeqTitle("hist", !isTrimSnap, isTrimSnap),
                      recordSeqHistorySub(actualRaw ? actualRaw.histCount : partition.histRowCount,
                        charsRh, preLenRaw, hitsRaw, coldRaw, r.cache_compare_source),
                      function(){ return histRaw || "（这一轮没有历史）"; }, "");
        if(!isTrimSnap){
          var currentRaw = "", injRaw = "";
          function appendRaw(m){
            if(!m) return "";
            if(actualRaw || rawHasExact(m) || m.content != null){
              return detailRawMessage(m, ++n, pictures);
            }
            // 用户 m20315 第 3 条：工具回调在原文里也要是 assistant——正文剥掉
            // 「【工具回调 xxx】」声明，交给 botRawHead 补成「[HH:MM] 【工具回调·xxx】」。
            var toolR = isToolNoteMsg(m);
            var body = toolR ? toolNoteBody(contentText(m.content)) : rawContent(m.content);
            if(m.role === "assistant") body = botRawHead(body, noteNameOf(m), toolR ? hhmm(m.ts) : "");
            // 用户 m12096 图2：合并后正文开头就是「## 段名」标题行，标签里已经写了段名，
            // 原文里别再重复一遍——按 m.head 精确匹配首行再切掉。
            if(m.head){
              var hnl = body.indexOf("\n");
              var hfirst = (hnl < 0 ? body : body.slice(0, hnl)).replace(/\s+$/, "");
              if(hfirst === String(m.head).replace(/\s+$/, "")) body = hnl < 0 ? "" : body.slice(hnl + 1);
            }
            body = rawTrimTail(body);
            n += 1;
            // 用户 m11094 第 1 条：注入段在原文里也标成「注入·段名」，别再写成 user。
            return rawMessageHtml(Object.assign({},m,{content:body}), n, pictures);
          }
          if(actualRaw){
            actualRaw.currentRows.forEach(function(m){ currentRaw += appendRaw(m); });
            if(inlineNote) currentRaw += inlineNote;
          } else {
            partition.currentRows.forEach(function(m){
              if(m && m.seg) return;
              currentRaw += appendRaw(m);
            });
          }
          h += rawBlock("sec:cur", recordSeqTitle("cur", true, false),
                        recordSeqCurrentSub(actualRaw ? actualRaw.currentCount : partition.currentMsgCount,
                          actualRaw ? actualRaw.currentChars : partition.plainChars, currentOriginHint),
                        function(){ return currentRaw || "（这一轮没有单独的本轮消息）"; }, "");
          // 用户 m03413 图4：插件注入段和宿主挪到末尾的动态段单独成「注入部分」，
          // 不再跟着本轮消息一起画——它们不是聊天消息，混在一起看不出谁塞的。
          var dynamicRow = reloc ? {role:"user",seg:"dynamic_tail",content:"<system_reminder>\n" + reloc + "\n</system_reminder>"} : null;
          var injParts = [].concat(partition.injRows.slice());
          if(!actualRaw){
            if(dynamicRow && pos.actual !== "tail") injParts.unshift(dynamicRow);
            if(dynamicRow && pos.actual === "tail") injParts.push(dynamicRow);
          } else {
            injParts = actualRaw.injectionRows.slice();
          }
          var rawCards = injParts.map(function(m){ return contextSegmentCard(m, pictures, r.media_aliases); });
          injRaw = segmentGroups(rawCards).map(function(group){
            var title = "[" + (++n) + "] " + group.label + (group.sources ? " · " + group.sources : "") +
              (group.position ? " · " + group.position : "");
            return esc(title) + "\n" + group.rows.map(segmentRawHtml).join("");
          }).join("\n\n");
          if(!injParts.some(function(m){return m.observationId;})) injRaw = rawTrimTail(injRaw);
          h += rawSection("sec:inj", recordSeqTitle("inj", true, false),
                        recordSeqInjectionSub(actualRaw ? actualRaw.segTotal : partition.segTotal,
                          actualRaw ? actualRaw.injChars : (partition.injChars + reloc.length)),
                        "<pre class='rawblk'>" + (injRaw || "（这一轮没有注入部分）") + "</pre>");
        }

        if(!isTrimSnap){
        // v3.90（用户 m05623 第 2 条）：裁切快照没有 agent 轨迹，④ 和那句空提示一起不画。
          // v3.93（用户 m07570 图7）：决策快照的 ④ 是决策模型那一次调用（trace 由
          // write_decision_snapshot 落盘时补），模板跟回复记录完全一样。
          // ④ 的统计胶囊跟美化档一模一样（用户 m33400 图1~3：说好三档统一，
          // 结果原文只有一句「思考 · 工具调用 · 工具返回」，没有步数/耗时/命中率）
          // v3.97（用户 m09615 图4）：轨迹挂在快照记录（r）上，d 只是外层壳；
          // 以前读 d.trace 永远是空的，页面才一直说「这一轮没有轨迹记录」。
          var tr4 = recordTrace(r, isDecSnap, false);
          var tchips4 = traceChips(tr4, _unrep);
          if(tchips4){
            h += rawBlock("sec:trace", recordSeqTitle("trace", true, false), "", function(){ return traceRawText(tr4, pictures); }, "", tchips4);
         } else {
           h += recordSecFoldHtml("sec:trace", recordSeqTitle("trace", true, false), "", RECORD_NO_TRACE_HTML);
       }
       }
        h += skipHtml;

       target.innerHTML = "<td colspan='" + cspan + "'>" + h + "</td>";
        pictures.bind(target);
        bindContextFolds(target, "record:" + name);
        bindRecordToolDefinitions(target, r.tool_definition_calls);
        target.setAttribute("data-loaded", "1");
        // v4.02（用户 m11629 图2）：详情里的转发卡要跟窗口一样只露三行
        fitForwardCards(target);
        // 用户 m28299 图3：详情里的引用也要补（以前这块 DOM 不在扫描范围里）
        fillQuoteMiss();
        restoreRowFolds(target, name);
        // 用户 m03969 图1：摘要卡的「展开」是渲染前按估算两行先挂上的，真没超两行的要当场量掉。
        // 以前这一步只在窗口画完时跑，记录页详情画完没人量，放得下的摘要也一直带着「展开（139 字）」。
        if(typeof settleFolds === "function") settleFolds(target);
        return;
      }
      // ①–⑤ 的标题与副标题由 RECORD_SEQ_TITLES / recordSeq*Sub 单点生成，三档与决策/回复两页共用。
      // ②③ 按轮次归属，独立说明本地前缀对比；均不等同服务商缓存。
      // v3.88（用户 m05012 第 4 条）：没有 system 内容时不画「展开」按钮。原来无条件
      // 渲染，可下面只有一行「这一轮没有 system 内容」，点开没有 body 就再也关不上。
      if(compare) stat = actualRaw.systemText;
     if(!isTrimSnap){
        // v3.90（用户 m05623 第 2 条）：裁切快照没有 system，整段不画。
        // 图8：② 系统提示词也收进同款整条可点 <details>，展开仍用 systemCardHtml。
        h += recordSecFoldHtml("sec:sys", recordSeqTitle("sys", true, false),
          "<span class='dim'>" + esc(recordSeqSystemSub(secNum("system", stat.length), statNames.length)) + "</span>",
          stat ? systemCardHtml(stat, VIEW) : "<div class='empty'>这一轮没有 system 内容</div>");
     }
      if(errs.length){
        h += "<div class='hint' style='color:var(--bad)'>有段渲染失败（已降级为静态文本）：" + esc(errs.join("；")) + "</div>";
      }
      // 三档共享 canonical 消息数组及轮次边界；显示投影只提供媒体/装饰。
      var bound2 = compare ? actualRaw.historyRows.length : boundX;
      var hist = compare ? actualRaw.historyRows : partition.messages.slice(0, bound2);
      var actualHistOk = !!(actualRaw && actualRaw.historyRows && actualRaw.historyRows.length === hist.length);
      // 用户 m10400 图5：② 历史消息里的转发被引用时，引用块里只剩 [Forward] 这个空标记，
      // 内容其实就在同一份快照的历史里。先把历史编进引用索引（③ 本轮优先，不覆盖），
      // 引用块才能按 id 找到那条转发、把里面的聊天记录画出来。
      Object.keys(QUOTE_HIST_ADDED).forEach(function(k){
        if(QUOTE_IDX[k] === QUOTE_HIST_ADDED[k]) delete QUOTE_IDX[k];
      });
      QUOTE_HIST_ADDED = {};
      var histCards = hist.map(function(m, i){
        return windowCardRow(detailCardRow(m, compare ? null : (r.display_messages || [])[i], pictures, r.media_aliases, VIEW));
      });
      var histIdx2 = buildQuoteIdx(histCards, []);
      Object.keys(histIdx2).forEach(function(k){
        if(QUOTE_IDX[k]) return;
        QUOTE_IDX[k] = histIdx2[k];
        QUOTE_HIST_ADDED[k] = histIdx2[k];
      });
      var preLen = partition.prefixKnown ? partition.prefixLen : -1;
      var hits2 = Math.max(0,Math.min(bound2,preLen)), miss2 = bound2-hits2;
      var chars2 = partition.historyChars;
      if(actualHistOk) chars2 = actualRaw.histChars;
      var histTitle = recordSeqTitle("hist", !isTrimSnap, isTrimSnap);
      var histMeta = "<span class='dim' data-histhead='1'>" + esc(recordSeqHistorySub(actualHistOk ? actualRaw.histCount : partition.histRowCount, chars2, preLen, hits2, miss2, r.cache_compare_source)) + "</span>";
      var histOuter = h;
      h = "";
      if(!hist.length) h += "<div class='empty'>这一轮没有历史</div>";
      var lastTs2 = "";
      // v4.30（用户 m14924）：② 的条数/字符改用「真正画出来的那几条」——f 位的本轮
      // 输入已经搬去 ③，标题还按 messages 全长写就会多算（96 条却只画 95 张）。
      var drawnChars2 = 0;
      var grpKey2 = null, grpRole2 = null, grpBuf2 = "", grpHead2 = "", grpNote2 = "", grpTools2 = 0;
      var flushGrp2 = function(){
        if(!grpBuf2) return;
        var ghead2 = grpToolsChip(grpHead2, grpTools2);
        h += "<div class='mgrp " + esc(grpRole2 || "user") + "'>" + ghead2 + grpBuf2 + "</div>";
        grpBuf2 = ""; grpHead2 = ""; grpTools2 = 0;
      };
      var kKeep = 0;
      hist.forEach(function(m, i){
        // 用户 m03413 图3：摘要已在 ② 单独一段，这里只画真正的聊天消息，别画两遍。
        // 历史只画 canonical 轮次边界内消息，不按缓存前缀挪动。
        var mm = histCards[i], c = mm.text;
        if(mm.tool_media){
          kKeep++;
          if(grpRole2 === "tool" && grpBuf2){
            grpBuf2 += toolMediaHtml(mm, VIEW, true);
            return;
          }
          flushGrp2(); grpKey2 = null; grpRole2 = null;
          h += toolMediaHtml(mm, VIEW);
          return;
        }
        if(m.role === "user"){
          var q0 = splitMetaAll(c)[0];
          if(q0 && q0.meta && q0.meta.ts) lastTs2 = shortTs(q0.meta.ts);
        }
        var histSub = !m.seg ? subagentNoticeOf(mm) : null;
        if(histSub){
          flushGrp2(); grpKey2 = null; grpRole2 = null;
          h += subagentReturnCardHtml(mm, histSub, (++kKeep), VIEW, rawExactOf(mm));
          return;
        }
        var gk = groupKeyOf(mm, i);
        if(gk !== grpKey2){
          flushGrp2();
          grpKey2 = gk; grpRole2 = m.role || "user";
          var multi2 = multiOf(mm);
          grpNote2 = (VIEW === "mixed" && (m.role === "user" || m.role === "assistant"))
            ? mixNoteOf(mm) : "";
          // 对照档每条都要有「角色 · N 字 · 原文」表头；一条里拼了好几条群消息时
          // 名字不止一个，就只写角色（用户 m51324 ⑧：②③ 缺表头）
          grpHead2 = ((m.role === "user" || m.role === "assistant") && (VIEW === "mixed" || !multi2))
            ? grpHeadHtml(m.role, multi2 ? "" : whoOf(mm), multi2 ? "" : uidOf(mm), multi2 ? false : youOf(mm), grpNote2, "\u0001", false, multi2 ? "" : gnickOf(mm)) : "";
        }
        if(mm.tools) grpTools2 += Number(mm.tools) || 0;
        drawnChars2 += (c || "").length;
        grpBuf2 += msgCards(mm, (++kKeep), VIEW, lastTs2, true);
        // v3.58（用户 m16875 图2）：调用记录已经在 msgCards 的正文末尾画过了，
        // 这里原来又补一份，同一条消息出现两套；卡片外那份删掉。
      });
     flushGrp2();
      var histBody = h;
      h = histOuter + recordSecFoldHtml("sec:hist", histTitle, histMeta, histBody);
     if(!isTrimSnap){
        var curMeta = "<span class='dim'>" + esc(recordSeqCurrentSub(compare ? actualRaw.currentCount : partition.currentMsgCount,
               compare || sameCurrent ? actualRaw.currentChars : partition.plainChars, currentOriginHint)) + "</span>";
        var curOuter = h;
        h = "";
        var atTail = (pos.actual === "tail"), relocBlock = "";
        var msgBlock = "", grpKey3 = null, grpRole3 = null, grpBuf3 = "", grpHead3 = "", grpTools3 = 0;
        var flushGrp3 = function(){
          if(!grpBuf3) return;
          // 用户 m03586：③ 以前直接把带占位符的组头拼进去，控制字符被画成「工具 ×0」。
          msgBlock += "<div class='mgrp " + esc(grpRole3 || "user") + "'>" + grpToolsChip(grpHead3, grpTools3) + grpBuf3 + "</div>";
          grpBuf3 = ""; grpHead3 = ""; grpTools3 = 0;
        };
        var currentList = compare ? actualRaw.currentRows : partition.currentRows;
        currentList.forEach(function(m, idx){
          // 用户 m03413 图4：注入段已经挪去 ⑤「注入部分」单独一段，这里只画本轮聊天消息。
          if(m && m.seg) return;
          if(!m) return;
          var mm3 = windowCardRow(detailCardRow(m, null, pictures, r.media_aliases, VIEW)), role3 = mm3.role;
          if(mm3.tool_media){
            if(grpRole3 === "tool" && grpBuf3){
              grpBuf3 += toolMediaHtml(mm3, VIEW, true);
              return;
            }
            flushGrp3(); grpKey3 = null;
            msgBlock += toolMediaHtml(mm3, VIEW);
            return;
          }
          var returned = subagentReturnParts(m, partition.roundInputKind);
          // 没有 round_input 元数据的旧记录（工具回调等）里，宿主原生子代理完成通知
          // 只按固定 Notice 形态识别：美化/对照档照样画成回传卡片，原文档保留完整 Notice。
          if(!returned && VIEW !== "raw" && !m.seg) returned = subagentNoticeOf(mm3);
          if(returned){
            flushGrp3(); grpKey3 = null;
            msgBlock += subagentReturnCardHtml(mm3, returned, idx + 1, VIEW, rawExactOf(mm3));
            return;
          }
          var gk3 = groupKeyOf(mm3, "f" + idx);
          if(gk3 !== grpKey3){
            flushGrp3(); grpKey3 = gk3; grpRole3 = mm3.seg ? "seg" : role3;
            var multi3 = multiOf(mm3);
            // 用户 m11094 第 1 条：注入段自己那张卡已经写了「N · 插件注入 / 段名」，
            // 上面再顶一个 user 组头就还是「2 个 user」，这里不画组头。
            grpHead3 = mm3.seg || (multi3 && VIEW === "pretty") ? "" : grpHeadHtml(role3,multi3?"":whoOf(mm3),multi3?"":uidOf(mm3),multi3?false:youOf(mm3),VIEW==="mixed"?mixNoteOf(mm3):"","\u0001",false,multi3?"":gnickOf(mm3));
          }
          grpBuf3 += msgCards(mm3, idx + 1, VIEW, "", true);
          if(mm3.tools) grpTools3 += Number(mm3.tools) || 0;
        });
        flushGrp3();
        // 用户 m12780 第 ② 条：宿主挪到本轮末尾的动态段以前借 systemCardHtml 画成 system 消息，
        // 现在走注入卡（组头 mgrp seg、标题写「动态段」），序号接着 ③ 里的真实消息往下排。
        if(!compare && reloc.length){
          relocBlock = relocCardHtml(reloc, VIEW, relocNames, partition.currentRows.length + 1, r.relocated_reminder);
        }
        h += msgBlock;
        if(inlineNote) h += "<div class='hint mono'>" + inlineNote + "</div>";
       if(compare ? !actualRaw.currentCount : !partition.currentMsgCount) h += "<div class='empty'>这一轮没有单独的本轮消息</div>";
        var curBody = h;
        h = curOuter + recordSecFoldHtml("sec:cur", recordSeqTitle("cur", true, false), curMeta, curBody);
        var actualInj = compare ? actualRaw.injectionRows : null;
        var reminderAttached = false;
        var injCards = contextSegments((actualInj || partition.injRows).map(function(m){
          var card = contextSegmentCard(m, pictures, r.media_aliases);
          if(!reminderAttached && card.seg === "dynamic_tail" && card.kind !== "handoff"){
            card.relocatedReminder = r.relocated_reminder;
            reminderAttached = true;
          }
          return card;
        }), VIEW, 1, true);
        var injMeta = "<span class='dim'>" + esc(recordSeqInjectionSub(compare ? actualRaw.segTotal : partition.segTotal,
               actualInj || (actualRaw && actualRaw.segTotal === partition.segTotal) ? actualRaw.injChars : (partition.injChars + reloc.length))) + "</span>";
        var injOuter = h;
        h = "";
        if(!atTail && relocBlock) h += relocBlock;
        h += injCards;
        if(atTail && relocBlock) h += relocBlock;
       if(compare ? (!actualRaw.injectionRows.length && !actualRaw.dynamicText) : (!partition.injRows.length && !reloc.length)) h += "<div class='empty'>这一轮没有注入部分</div>";
        var injBody = h;
        h = injOuter + recordSecFoldHtml("sec:inj", recordSeqTitle("inj", true, false), injMeta, injBody);
     }
      if(!isTrimSnap){
      // v3.90（用户 m05623 第 2 条）：裁切快照没有 agent 轨迹，④ 和那句空提示一起不画。
        // v3.93（用户 m07570 图7）：决策快照的 ④ 同样用 trace，不再整段跳过。
        var tr = recordTrace(r, isDecSnap, VIEW === "pretty");
       var th = traceHtml(tr, _unrep, r.media_aliases, VIEW === "mixed" ? pictures : null, isDecSnap ? r : null);
        h += th || recordSecFoldHtml("sec:trace", recordSeqTitle("trace", true, false), "", RECORD_NO_TRACE_HTML);
     }
      h += skipHtml;
     target.innerHTML = "<td colspan='" + cspan + "'>" + h + "</td>";
      pictures.bind(target);
      bindContextFolds(target, "record:" + name);
      bindRecordToolDefinitions(target, r.tool_definition_calls);
      target.setAttribute("data-loaded", "1");
      // v4.02（用户 m11629 图2）：同上，别让转发卡在详情里铺开
      fitForwardCards(target);
      // 用户 m28299 图3：详情里的引用同样要补图 / 补原话
      fillQuoteMiss();
      restoreRowFolds(target, name);
      // 用户 m03969 图1：同上，画完就地量一次，放得下的摘要卡不留「展开」。
      if(typeof settleFolds === "function") settleFolds(target);
    };
    var ckey = String(ctxSid) + "|" + name;
    if(roundRecCache[ckey]){ paint(roundRecCache[ckey]); return; }
    // v4.9x（task-9）：悬停预取把同一份记录写进 lib-3 的快照缓存，以前这里只认自己的
    // roundRecCache，预取过也照样再下载一遍（实测点开一行 329 KB 的记录被请求两次）。
    // 现在预取过就直接画；没预取过就发请求，并在途去重（来回点也只发一个）。
    var cached = snapCacheGet(ctxSid, name);
    if(cached){
      var c = {ok: true, record: cached, cached: true};
      roundRecCache[ckey] = c;
      paint(c);
      return;
    }
    var openSid = ctxSid, requestedView = VIEW;
    snapPrefetchHold++;   // 用户点开的这份优先：先别让扫行预取抢宿主线程
    var slowHint = setTimeout(function(){
      if(target.getAttribute("data-loaded") || target.style.display === "none") return;
      target.innerHTML = "<td colspan='" + cspan + "'><div class='hint'>这条记录较大，正在读取…（已暂停后台预取，读完自动补上刷新）</div></td>";
    }, 1200);
    var finish = function(){ clearTimeout(slowHint); releaseUserWait(); };
    loadRowRecord(openSid, name).then(function(d){
      if(openSid !== ctxSid || requestedView !== VIEW){ finish(); return; }
      if(d){
        roundRecCache[ckey] = d;
        try{ paint(d); }finally{ finish(); }
        return;
      }
      finish();
    }, function(e){
      if(openSid === ctxSid){
        target.innerHTML = "<td colspan='" + cspan + "'><div class='hint'>读取失败：" + esc((e && e.message) || String(e)) + "</div></td>";
      }
      finish();
    });
  }

  // ---------------------------------------------------------------- 改名 / 隐藏

  function startRename(btn){
    var sid = btn.getAttribute("data-rename");
    var head = btn.parentNode;
    var nm = head.querySelector(".nm");
    if(!nm || head.querySelector(".nm-edit")) return;
    var cur = aliases[sid] || "";
    var inp = document.createElement("input");
    inp.type = "text";
    inp.className = "nm-edit";
    inp.value = cur;
    inp.placeholder = shortSid(sid);
    nm.style.display = "none";
    head.insertBefore(inp, nm);
    inp.focus();
    inp.select();
    var done = false;
    function finish(save){
      if(done) return;
      done = true;
      var v = inp.value.trim();
      inp.remove();
      nm.style.display = "";
      if(!save) return;
      post(API + "/aliases?sid=" + encodeURIComponent(sid) + "&alias=" + encodeURIComponent(v))
        .then(function(d){ aliases = d.items || aliases; renderCtxList(); })
        .catch(function(err){ mdAlert("改名失败：" + err.message); });
    }
    inp.onkeydown = function(e){
      if(e.key === "Enter"){ e.preventDefault(); finish(true); }
      else if(e.key === "Escape"){ e.preventDefault(); finish(false); }
    };
    inp.onblur = function(){ finish(true); };
  }

  // 点垃圾桶先问一句：只隐藏，还是把插件记录也删了
  function askRemove(sid){
    var mask = document.createElement("div");
    mask.className = "mask";
    mask.innerHTML =
      "<div class='dlg'>" +
        "<h3>「" + esc(displayName(sid)) + "」</h3>" +
        "<p>隐藏：只从这个页面拿掉，日志、窗口、请求记录都留着，随时能在设置页恢复。</p>" +
        "<p class='p2'>删除记录：把这个会话在本插件里产生的东西全删掉 —— 消息日志、窗口日志、" +
        "请求记录、备注名、单群配置、攒着的计数。删了恢复不了；" +
        "框架自己的聊天记录不受影响。</p>" +
        "<div class='dlg-btns'>" +
          "<button data-act='cancel'>取消</button>" +
          "<button data-act='hide'>只隐藏</button>" +
          "<button class='danger' data-act='del'>删除记录</button>" +
        "</div>" +
      "</div>";
    document.body.appendChild(mask);
    function close(){ if(mask.parentNode) mask.parentNode.removeChild(mask); }
    mask.addEventListener("click", function(e){
      if(e.target === mask){ close(); return; }
      var btn = e.target.closest ? e.target.closest("[data-act]") : null;
      if(!btn) return;
      var act = btn.getAttribute("data-act");
      close();
      if(act === "hide") hideSession(sid);
      else if(act === "del") deleteSession(sid);
    });
  }

  function hideSession(sid){
    post(API + "/session-hide?sid=" + encodeURIComponent(sid)).then(function(){
      ctxSessions = ctxSessions.filter(function(s){ return s.sid !== sid; });
      renderCtxList();
    }).catch(function(e){ mdAlert("隐藏失败：" + e.message); });
  }

  function deleteSession(sid){
    post(API + "/session-delete?sid=" + encodeURIComponent(sid)).then(function(d){
      var c = d.counts || {}, parts = [];
      if(c.decisions) parts.push("消息日志 " + c.decisions + " 条");
      if(c.windows) parts.push("窗口日志 " + c.windows + " 条");
      if(c.requests) parts.push("请求记录 " + c.requests + " 份");
      // v3.64（用户 m18870）：轨迹并进请求快照，删会话不再单列轨迹。
      if(c.media) parts.push("图片副本 " + c.media + " 张");
      if(c.aliases) parts.push("备注名");
      if(c.overrides) parts.push("单群配置");
      if(c.state) parts.push("计数存档");
      mdAlert("已删除「" + displayName(sid) + "」的插件记录：\n" + (parts.join("、") || "（本来就没有记录）"));
      ctxSessions = ctxSessions.filter(function(s){ return s.sid !== sid; });
      renderCtxList();
    }).catch(function(e){ mdAlert("删除失败：" + e.message); });
  }

  // ---------------------------------------------------------------- 交互

  function setAuto(on){
    if(autoTimer){ clearInterval(autoTimer); autoTimer = null; }
    if(on){
      autoTimer = setInterval(function(){ if(!document.hidden) load(false, true); }, 5000);
      if(headTimer) clearInterval(headTimer);
      headTimer = setInterval(headTick, 1000);
      startStateTimer(); startSlowTimer();
    }
    else { if(headTimer){ clearInterval(headTimer); headTimer = null; } headSid = ""; stopStateTimer(); stopSlowTimer(); }
    setSwitch("sw-auto", !!on);
  }
  // 用户 m3394 图2：新记录以前要等 5 秒那一轮整表重拉才发现。改成每秒问一次
  // 「记录指纹」（几十字节，后端只 scandir 一次目录），指纹变了才拉正文与列表。
  var headTimer = null;
  var headSid = "", headSig = "";
  function headTick(){
    if(document.hidden) return;
    tickSubagentTimes();
    if(!ctxSid || ctxListLoad) return;
    var sid = ctxSid;
    get(API + "/records-head?sid=" + encodeURIComponent(sid), {signal: ctxSignal()}).then(function(d){
      if(!d || !d.ok || sid !== ctxSid) return;
      var sig = String(d.count) + ":" + String(d.newest_ns);
      if(sid !== headSid){ headSid = sid; headSig = sig; return; }
      if(sig === headSig) return;
      headSig = sig;
      refreshSelectedCtx(sid, { skipTrends: true, skipTrendLane: true });
    }).catch(function(){});
  }
  // ⑤ 走势图三件套单独一个慢定时器：/windows、/decision-rounds、/requests?light=1
  // 只为柱子服务，没必要跟正文一样 5 秒一次。受同一个「自动刷新」开关管。
  var slowTimer = null;
  var slowMissed = false;
  function slowTick(){
    if(document.hidden || !ctxSid) return;
    // v4.9x（task-9）：用户正等一条记录时（单条常 0.1~2 秒，慢的要 8~9 秒），这一轮的
    // /windows(243 KB) + /decision-rounds(263 KB) + /requests light(50 KB) 并发只会把它
    // 挤得更慢。这一轮让给用户那份并记下来，等它回来立刻补跑，刷新语义不丢。
    if(snapPrefetchHold){ slowMissed = true; return; }
    slowMissed = false;
    refreshCtxTrends(ctxSid);
    loadRoundLane(ctxSid, "trend");
  }
  function releaseUserWait(){
    if(snapPrefetchHold > 0) snapPrefetchHold--;
    if(snapPrefetchHold || !slowMissed) return;
    slowMissed = false;
    slowTick();
  }
  function startSlowTimer(){
    if(slowTimer) return;
    slowTimer = setInterval(function(){
      slowTick();
    }, SLOW_MS);
  }
  function stopSlowTimer(){
    if(slowTimer){ clearInterval(slowTimer); slowTimer = null; }
  }

  function hydrateCtxRounds(){
    if(!ctxSid || ctxRoundsFull) return false;
    var rc = cacheGet("rounds");
    if(!rc || rc.sid !== ctxSid || !Array.isArray(rc.items)) return false;
    ctxRounds = rc.items;
    ctxRoundsFull = true;
    ctxKeep = Number(rc.keep || 0) || 0;
    return true;
  }
  function hydrateCtxDecisions(){
    if(!ctxSid || ctxDecisionsSid === ctxSid || ctxDecisionsError) return;
    var dc = cacheGet("decisions");
    if(!dc || dc.sid !== ctxSid || !Array.isArray(dc.items)) return;
    ctxDecisions = dc.items;
    ctxDecisionsSid = ctxSid;
    // 缓存只负责直出；时间戳仍为 0，进入时会向后台核对。
  }
  function hydrateCtxTrends(){
    if(!ctxSid || (ctxTrendReq && ctxTrendDec)) return;
    var tr = !ctxTrendReq && cacheGet("trendreq"), td = !ctxTrendDec && cacheGet("trenddec");
    var req = tr && tr.version === 3 && tr.sid === ctxSid;
    var dec = td && td.version === 3 && td.sid === ctxSid;
    // 首屏不能只拿半份旧趋势画图，也不能盖掉已经回来的新数据。
    if(!(ctxTrendReq || req) || !(ctxTrendDec || dec)) return;
    if(req){
      ctxTrendRounds = tr.items || [];
      ctxSnapKeep = Number(tr.snapKeep || 0) || ctxSnapKeep;
      ctxSnapTotal = Number(tr.snapTotal || 0) || ctxSnapTotal;
      ctxTrendReq = true;
    }
    if(dec){
      ctxDecTrend = td.items || [];
      ctxDecFolded = Number(td.folded || 0) || 0;
      ctxTrendDec = true;
    }
  }
  function paintFromCache(){
    var ov = cacheGet("ov");
    // 缓存直出时不改副标题，避免右上按钮位置跳动。
    if(ov){ try{ renderCards(ov, true); }catch(e){} }
    var cs = cacheGet("sessions");
    if(cs){ try{
      ctxSessions = cs.items || [];
      syncSubagentRuns([], 0);
      aliases = cs.aliases || aliases;
      if(cs.health) renderHealth(cs.health);
    }catch(e){} }
    var wc = cacheGet("win");
    if(wc && wc.sid && (!ctxSessions.length || ctxSessions.some(function(s){ return s.sid === wc.sid; }))){
      ctxSid = wc.sid;
      ctxWin = wc.win || null;
      ctxTrims = wc.trims || [];
      ctxTrimKeep = Number(wc.trimKeep || 0) || 0;
      ctxSnapKeep = Number(wc.snapKeep || 0) || 0;
      ctxSnapTotal = Number(wc.snapTotal || 0) || 0;
    }
    if(cs){ try{ renderCtxList(); }catch(e){} }
    paintCtxPaneFromCache();
  }
  function paintCtxPaneFromCache(){
    syncCtxPaneVisibility();
    if(ctxPane === "rounds"){
      hydrateCtxRounds();
      if(ctxRoundsFull) renderCtxRounds(ctxRounds);
      else document.getElementById("ctx-rounds").innerHTML = "<div class='empty'>正在读取回复记录…</div>";
    } else if(ctxPane === "decisions"){
      hydrateCtxDecisions();
      renderCtxDecisions(ctxDecisions);
    } else {
      hydrateCtxTrends();
      renderCtxWindow(ctxWin);
    }
  }

  // 用户 m01874：模型没配时首页「设置」按钮亮个红点，点进去设置页里再逐级指到具体那一行。
  // 30 秒问一次后端就够了，别跟着 5 秒的刷新一直打接口。
  var modelDotAt = 0;
  function paintModelDot(missing){
    var b = document.getElementById("btn-settings");
    if(!b) return;
    var old = b.querySelector(".mdot");
    if(old && old.parentNode) old.parentNode.removeChild(old);
    if(!missing || !missing.length) return;
    var names = missing.map(function(it){ return it.label || it.key || ""; }).filter(function(s){ return s; });
    b.insertAdjacentHTML("beforeend", "<span class='mdot' aria-label='" + esc(names.join("、") + " 还没配") + "'></span>");
  }
  function loadModelDot(){
    var now = Date.now();
    if(now - modelDotAt < 30000) return;
    modelDotAt = now;
    get(API + "/model-check", {signal: homeSignal()}).then(function(d){
      paintModelDot((d && d.missing) || []);
    }).catch(function(){});
  }

  function refreshSelectedCtx(sid, opts){
    opts = opts || {};
    if(ctxPane === "decisions") loadCtxDecisions(sid);
    if(ctxPane === "rounds") loadRoundLane(sid, "table");
    refreshCtxWinBody(sid);
    if(!opts.skipTrends) refreshCtxTrends(sid);
    if(!opts.skipTrendLane) loadRoundLane(sid, "trend");
  }
  var ctxPrefetchTimer = null;
  var ctxPrefetchChain = "";
  function queueCtxPrefetch(sid){
    if(ctxPrefetchTimer !== null) clearTimeout(ctxPrefetchTimer);
    ctxPrefetchTimer = setTimeout(function(){
      ctxPrefetchTimer = null;
      if(sid !== ctxSid || document.hidden || ctxPrefetchChain === sid) return;
      // v4.9x（task-9）：首屏这四份大 JSON（回复表 275 KB、windows 243 KB、决策 276 KB、
      // 决策轻量 263 KB）以前一起发。宿主对这几份大响应没有并行收益：实测 4 个并发各自
      // 0.85~1.5 秒，单独跑只要 17~94 毫秒。改成一份接一份，请求份数不变，峰值并发从 4
      // 降到 1~2，首屏不再自己把后端排队。
      var steps = [];
      if(ctxPane !== "rounds" && !ctxRoundsFull) steps.push(function(){ return loadRoundLane(sid, "table"); });
      if(ctxPane !== "decisions" && ctxDecPrefetched !== sid){
        steps.push(function(){ ctxDecPrefetched = sid; return loadCtxDecisions(sid); });
      }
      // ⑥ 切会话时 /windows + /decision-rounds 不跟首屏抢带宽，挪到这 1.5 秒之后。
      // 用户 m30814 第 4 项：首屏已经立刻发过趋势；两路都新鲜、或在途，就不再补一份。
      steps.push(function(){
        if(ctxTrendReq && ctxTrendDec && ctxTrendAt && (Date.now() - ctxTrendAt) < SLOW_MS) return null;
        if(ctxTrendInFlight && ctxTrendInFlightSid === sid) return ctxTrendInFlight;
        var lane = ctxRoundsLoads ? ctxRoundsLoads.trend : null;
        if(lane && lane.promise && ctxTrendDec && ctxTrendAt && (Date.now() - ctxTrendAt) < SLOW_MS) return lane.promise;
        return refreshCtxTrends(sid);
      });
      ctxPrefetchChain = sid;
      var i = 0;
      function next(){
        if(i >= steps.length || sid !== ctxSid || document.hidden){ ctxPrefetchChain = ""; return; }
        var p = null;
        try{ p = steps[i++](); }catch(e){ p = null; }
        if(p && p.then) p.then(next, next); else next();
      }
      next();
    }, 1500);
  }
  var ctxListLoad = null;
  function load(warmStart, timerTick){
    if(document.hidden) return;
    loadOverview(homeSignal());
    loadModelDot();
    if(ctxListLoad) return ctxListLoad;
    var startedSid = warmStart === true ? ctxSid : "";
    // ⑤ 定时轮询只刷首屏可见的正文与列表；走势图三件套交给 SLOW_MS 的慢定时器。
    var opts = timerTick ? { skipTrends: true, skipTrendLane: true } : null;
    if(startedSid) refreshSelectedCtx(startedSid, opts);
    var request = ++subagentRequest;
    var loadJob = getContextSessions(false, ctxSignal()).then(function(d){
      cachePut("sessions", {items: d.items || [], aliases: d.aliases || {}, health: d.health || null});
      ctxSessions = d.items || [];
      syncSubagentRuns(ctxSessions, request);
      aliases = d.aliases || aliases;
      if(d.health) renderHealth(d.health);
      if(ctxSid && ctxSessions.some(function(s){ return s.sid === ctxSid; })){
        renderCtxList();
        if(ctxSid !== startedSid) refreshSelectedCtx(ctxSid, opts);
        if(!ctxRoundsFull || ctxDecPrefetched !== ctxSid) queueCtxPrefetch(ctxSid);
      } else if(ctxSessions.length){
        openCtx(ctxSessions[0].sid);
        queueCtxPrefetch(ctxSid);
      } else {
        invalidateCtxRequests();
        ctxSid = ""; ctxWin = null; ctxSnap = null; ctxRounds = []; ctxTrendRounds = []; ctxTrims = []; ctxTrimKeep = 0;
        renderCtxList();
        syncCtxPaneVisibility();
        if(ctxPane === "window") renderCtxWindow(null);
        else document.getElementById("ctx-rounds").innerHTML = "<div class='empty'>选一个会话</div>";
      }
    }).catch(function(e){
      if(isAbortError(e)) return;
      document.getElementById("ctx-list").innerHTML = '<div class="empty">读取失败：' + esc(e.message) + "</div>";
    }).then(function(){ if(ctxListLoad === loadJob) ctxListLoad = null; });
    ctxListLoad = loadJob;
    return ctxListLoad;
  }

  // 状态点每 2 秒自己刷一次：只改那几个字，不重画列表，
  // 免得用户正看着的时候列表跳一下（重画会丢滚动位置和悬停状态）。
  // 受「自动刷新」开关管：关掉就整个停，否则那个开关等于没做（审查 bug）
  function startStateTimer(){
    if(!stateTimer) stateTimer = setInterval(pollStates, 2000);
    pollStates();
  }
  var statePollPending = false;
  function pollStates(){
    if(document.hidden || statePollPending) return;
    statePollPending = true;
    var sid = ctxSid;
    var baseline = ctxSessions.find(function(s){ return s.sid === sid; });
    function roundSig(s){ return (Number(s.rounds) || 0) + ":" + (Number(s.last_ts) || 0); }
    var oldSig = pollRoundSig[sid];
    if(oldSig === undefined && baseline) oldSig = roundSig(baseline);
    var request = ++subagentRequest;
    getContextSessions(true, ctxSignal()).then(function(d){
      if(!stateTimer || document.hidden) return;
      syncSubagentRuns(d.items || [], request);
      tickSubagentTimes();
      var map = Object.create(null);
      (d.items || []).forEach(function(s){ map[s.sid] = s; });
      // 滚动时不触碰状态栏布局，但仍检测并拉取新回复。
      if(!isScrolling()){
        if(d.health) renderHealth(d.health);
        paintStateNodes(map);
        tickEtas();
      }
      var current = sid && sid === ctxSid && map[sid];
      if(current){
        var sig = roundSig(current);
        pollRoundSig[sid] = sig;
        if(oldSig !== undefined && oldSig !== sig){
          ctxRoundsDirty = true;
          if(ctxPane === "rounds") refreshCtxRounds(sid, true, true);
          else if(ctxPane === "decisions") loadCtxDecisions(sid, true);
          else loadRoundLane(sid, "trend", true);
        }
      }
      (ctxSessions || []).forEach(function(s){
        var n = map[s.sid];
        if(!n) return;
        s.busy = n.busy; s.stalled = n.stalled;
        s.queued = n.queued; s.busy_seconds = n.busy_seconds; s.busy_since = n.busy_since;
        s.retry_in = n.retry_in; s.retry_count = n.retry_count; s.last_error = n.last_error;
        s.muted = n.muted; s.muted_skipped = n.muted_skipped;
        s.last_mark = n.last_mark; s.last_mark_ago = n.last_mark_ago;
        s.counter = n.counter; s.threshold = n.threshold; s.trigger_mode = n.trigger_mode;
      });
    }).catch(function(e){
      if(isAbortError(e)) return;
      if(!stateTimer || document.hidden || isScrolling()) return;
      var map = Object.create(null);
      ctxSessions.forEach(function(s){ map[s.sid] = s; });
      paintStateNodes(map);
      tickEtas();
    }).then(function(){ statePollPending = false; });
  }

  async function togglePlugin(){
    var node = document.getElementById("sw-plugin");
    if(node) node.classList.add("busy");
    try{
      var d = await get(CORE + "/config");
      var cfg = d.config || {};
      cfg.enabled = !pluginEnabled;
      var r = await fetch(CORE + "/config", {
        method: "PUT", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({config: cfg})
      });
      if(!r.ok) throw new Error("保存失败 HTTP " + r.status);
      var r2 = await fetch(CORE + "/reload", {method: "POST", credentials: "same-origin"});
      if(!r2.ok) throw new Error("重载失败 HTTP " + r2.status);
      setTimeout(load, 800);
    }catch(e){
      mdAlert("切换失败：" + e.message);
    }finally{
      if(node) node.classList.remove("busy");
    }
  }

  document.getElementById("ctx-list").addEventListener("click", function(e){
    // 胶囊在会话项里面，先判它，否则点胶囊会顺带切会话
    var cfgBtn = e.target.closest ? e.target.closest("[data-cfg]") : null;
    if(cfgBtn){
      e.stopPropagation();
      var cfgSid = cfgBtn.getAttribute("data-cfg");
      location.href = "/page/plugin/" + encodeURIComponent(PLUGIN_ID) +
        "/settings/?sid=" + encodeURIComponent(cfgSid);
      return;
    }
    var swm = e.target.closest ? e.target.closest("[data-swm]") : null;
    if(swm){
      e.stopPropagation();
      setSessionEnabled(swm.getAttribute("data-swm"), !swm.classList.contains("on"));
      return;
    }
    var ren = e.target.closest ? e.target.closest("[data-rename]") : null;
    if(ren){ e.stopPropagation(); startRename(ren); return; }
    var del = e.target.closest ? e.target.closest("[data-hide]") : null;
    if(del){ e.stopPropagation(); askRemove(del.getAttribute("data-hide")); return; }
    var fld = e.target.closest ? e.target.closest("[data-foldsid]") : null;
    if(fld){ e.stopPropagation(); toggleFoldSid(fld.getAttribute("data-foldsid")); return; }
    var gfl = e.target.closest ? e.target.closest("[data-grpfold]") : null;
    if(gfl){ e.stopPropagation(); toggleFoldGroup(gfl.getAttribute("data-grpfold")); return; }
    var it = e.target.closest ? e.target.closest("[data-ctx]") : null;
    if(it) openCtx(it.getAttribute("data-ctx"));
  });
  // 用户本轮第 ③ 条：点注入卡上的「联动美化 / 通用美化」标签换档。
  // 标签的 data-segstyle 记的是当前档位，点一下换到另一档，再重画这一行。
  // 用户 m15963 第 5 条：换档重画会把行内 ①②③④ 的展开状态一起清掉（重画后全部
  // 回到 display:none），刚点开的卡片就「回弹」关上了。重画前先按 setView 同一套
  // 口径记下这一行摊开了哪几块，重画后 restoreRowFolds 会照它摊回去。
  function rememberRowFolds(tr){
    if(!tr) return;
    var nm = tr.getAttribute("data-detail");
    if(!nm) return;
   var idxs = [];
   Array.prototype.forEach.call(tr.querySelectorAll("[data-foldbody]"), function(el, i){
     if(el.style.display !== "none") idxs.push(i);
   });
    var openFolds = [];
    Array.prototype.forEach.call(tr.querySelectorAll("details[data-context-fold]"), function(el){
      if(el.open) openFolds.push(el.getAttribute("data-context-fold"));
    });
    if(idxs.length || openFolds.length) restoreFolds[nm] = {bodies: idxs, folds: openFolds};
    else delete restoreFolds[nm];
  }
  // 同一张记录表里可以同时摊开多条详情。换档时重画全部已摊开的行，避免其他行停在旧档。
  // 先把每条摊开的行折了哪几块记下来，再按名字逐条走老路重画（restoreRowFolds 会照原样摊回）。
  function repaintOpenRequestRows(){
    var names = [];
    Array.prototype.forEach.call(document.querySelectorAll("#ctx-rounds tr.round-detail"), function(tr){
      if(tr.style.display === "none") return;
      var nm = tr.getAttribute("data-detail");
      if(!nm) return;
      rememberRowFolds(tr);
      names.push(nm);
    });
    for(var i = 0; i < names.length; i++) repaintRequestRow(names[i]);
  }
  function segStyleClick(e){
    var t = e && e.target;
    if(!t || !t.closest) return false;
    var sp = t.closest("[data-segstyle]");
    if(!sp) return false;
    if(e.preventDefault) e.preventDefault();
    if(e.stopPropagation) e.stopPropagation();
    var cur = String(sp.getAttribute("data-segstyle") || "") === "generic" ? "generic" : "alife";
    setSegStyle(cur === "alife" ? "generic" : "alife");
    // 另一张页签缓存下来的 DOM 还是旧档排版：快照里换完档再切回记录详情会看到旧美化。
    // 丢掉这份缓存，切回去时 setCtxPane 会按新档整表重画；已展开的行由 paneOpen 照原样再展开。
    ctxPaneCache = Object.create(null);
    var row = sp.closest("tr[data-detail]");
    if(row){ repaintOpenRequestRows(); return true; }
    // 窗口快照里的注入卡（含 observationGroupsHtml 合并出的「动态注入」折叠行）不在
    // tr[data-detail] 里。整块按新档原地重画：renderCtxWindow 会把滚动位置放回原处，
    // bindContextFolds 也会按 contextOpen 把刚摊开的折叠行重新摊开。
    var win = sp.closest("#ctx-window");
    if(win){
      grabWinAnchor("view");
      renderCtxWindow(ctxWin, true);
    }
    return true;
  }
  // 换档后只重画这一行：清掉 data-loaded 再走一遍展开逻辑，不整页刷新。
  function repaintRequestRow(name){
    var rows = document.querySelectorAll("#ctx-rounds tr"), target = null;
    for(var i = 0; i < rows.length; i++){
      if(rows[i].getAttribute("data-detail") === name){ target = rows[i]; break; }
    }
    if(!target) return;
    target.removeAttribute("data-loaded");
    target.style.display = "none";
    toggleRequestRow(name);
  }
  document.getElementById("ctx-rounds").addEventListener("click", function(e){
    // 用户本轮第 ③ 条：注入卡上的「联动美化 / 通用美化」标签，点了就地换档重画这一行。
    if(segStyleClick(e)) return;
    var pgBtn = e.target.closest ? e.target.closest("button[data-pg]") : null;
    if(pgBtn){
      if(pgBtn.disabled) return;
      var act = pgBtn.getAttribute("data-pg");
      // 用户 m07111 图3：同一块 #ctx-rounds 里放着两张表，页脚按钮得看自己属于哪一张。
      var pgWrap = (pgBtn.closest ? pgBtn.closest(".pg") : null);
      if(pgWrap && pgWrap.getAttribute("data-pgpane") === "decisions"){
        var dPages2 = Math.max(1, Math.ceil(ctxDecisions.length / CTX_PAGE_SIZE));
        if(act === "first") ctxDecisionPage = 0;
        else if(act === "prev") ctxDecisionPage -= 1;
        else if(act === "next") ctxDecisionPage += 1;
        else if(act === "last") ctxDecisionPage = dPages2 - 1;
        if(ctxDecisionPage < 0) ctxDecisionPage = 0;
        if(ctxDecisionPage > dPages2 - 1) ctxDecisionPage = dPages2 - 1;
        renderCtxDecisions(ctxDecisions, true);
        return;
      }
      var pages = Math.max(1, Math.ceil(ctxRounds.length / CTX_PAGE_SIZE));
      if(act === "first") ctxRoundPage = 0;
      else if(act === "prev") ctxRoundPage -= 1;
      else if(act === "next") ctxRoundPage += 1;
      else if(act === "last") ctxRoundPage = pages - 1;
      renderCtxRounds(ctxRounds, true);
      return;
    }
    // v4.42（用户 m24522 图6）：记录详情里的转发卡以前点不动——[data-fwd] 只在窗口面板的
    // winClick 里接，这边没人管。补一条，跟窗口里一样弹大框。
    var fw2 = e.target.closest ? e.target.closest("[data-fwd]") : null;
    if(fw2 && !(e.target.closest && e.target.closest("a"))){ openFwdPop(fw2); return; }
    // 详情里的「展开全文」和「收起历史」以前点不动——事件只绑在窗口面板上，请求表这边没人接
    var dyf2 = e.target.closest ? e.target.closest("[data-dyfold]") : null;
    if(dyf2){ toggleDyFold(dyf2); return; }
    var more = e.target.closest ? e.target.closest("[data-more]") : null;
    if(more){ toggleMore(more); return; }
    var fold = e.target.closest ? e.target.closest("[data-fold]") : null;
    if(fold){ toggleFold(fold); return; }
    // 结果格里的「重试 N 次 · 已成功」：点它直接打开重试那一轮的记录（回复就在那份快照里）
    var rl = e.target.closest ? e.target.closest("[data-round-link]") : null;
    if(rl){ e.stopPropagation(); openRoundByName(rl.getAttribute("data-round-link")); return; }
    var tr = e.target.closest ? e.target.closest("tr.round-row") : null;
    if(tr) toggleRequestRow(tr.getAttribute("data-round"));
  });

  document.getElementById("sw-auto").onclick = function(){ setAuto(!autoTimer); };
  document.getElementById("sw-plugin").onclick = togglePlugin;
  // v3.69（用户 m21003 第 1 条）：撤掉切页时的「打开中…」＋整页变淡＋40ms 延迟。
  // 用户觉得那个过渡是多余的多余闪动，直接跳更干净。
  document.getElementById("btn-settings").onclick = function(){
    try{ localStorage.setItem("mdp_page", "settings"); }catch(x){}
    location.href = "/page/plugin/" + encodeURIComponent(PLUGIN_ID) + "/settings/";
  };
  // 用户 m04471 第 1 条：首页右上角加热重载——以前改完设置/代码要回桌面端重载，来回切很烦。
  // 走的就是「设置页切总开关」用的那个 POST /reload，轻量、不动配置。
  async function reloadPlugin(){
    var b = document.getElementById("btn-reload");
    if(b){ b.disabled = true; b.classList.add("busy"); }
    try{
      var r = await fetch(CORE + "/reload", {method: "POST", credentials: "same-origin"});
      if(!r.ok) throw new Error("HTTP " + r.status);
      var sub = document.getElementById("subtitle");
      if(sub) sub.textContent = "已重载，正在刷新…";
      setTimeout(load, 600);
    }catch(e){
      mdAlert("重载失败：" + (e && e.message ? e.message : e));
    }finally{
      if(b){ b.disabled = false; b.classList.remove("busy"); }
    }
  }
  // v3.71（用户 m23596 第 4 条）：设置页拨完开关马上点回首页时，只来得及把配置
  // PUT 出去（keepalive 补发），插件还没来得及热重载。它在 localStorage 留了标记，
  // 首页打开时补一次 reload，免得「配置改了但行为没变」。
  (function(){
    var need = "0";
    try{ need = localStorage.getItem("mdp_need_reload") || "0"; }catch(x){}
    if(need !== "1") return;
    try{ localStorage.removeItem("mdp_need_reload"); }catch(x){}
    fetch(CORE + "/reload", {method: "POST", credentials: "same-origin"})
      .then(function(r){ if(!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .catch(function(){ try{ localStorage.setItem("mdp_need_reload", "1"); }catch(x){} });
  })();
  document.getElementById("btn-reload").onclick = reloadPlugin;
  // 三档开关现在长在窗口标题行里（每次重画都会重建），只能用事件委托
  document.addEventListener("click", function(e){
    if(e.target && e.target.id === "hbar-fix"){ resumeAllMuted(); return; }
    if(e.target && e.target.id === "hbar-wd"){ ackWatchdog(); return; }
    if(e.target && e.target.id === "hbar-fail"){ ackFail(); return; }
    var b = (e.target && e.target.closest) ? e.target.closest("button[data-view]") : null;
    if(b) setView(b.getAttribute("data-view"));
  });

  window.addEventListener("message", function(e){
    var d = e.data;
    if(!d || d.channel !== CHANNEL) return;
    // 只认外层窗口发来的消息（审查报告）：原来只比对 channel 字串，同源页面里
    // 任何窗口都能改主题。e.source 判父窗口在反代/sandbox 下也稳。
    if(e.source && e.source !== parent) return;
    if(d.kind === "context" && d.context){
      var th = d.context.isDark ? "dark" : "light";
      document.documentElement.setAttribute("data-theme", th);
      try{ localStorage.setItem("mdp_theme", th); }catch(x){}
    }
  });
  try { parent.postMessage({channel: CHANNEL, kind: "ready"}, "*"); } catch(err) {}

  // v20 G1：离开页面（含进入 bfcache）时立刻中止首页/记录页的在途请求并取消预取定时器。
  function abortAllPageRequests(){ abortCtxRequests(); abortHomeRequests(); }
  window.addEventListener("pagehide", abortAllPageRequests);
  window.addEventListener("beforeunload", abortAllPageRequests);

  paintViewSw();
  watchFolds();
  ltWatch();
  // 用户 m11651：初始化时无条件挂页签委托（renderCtxWindow 在非窗口页签会提前返回）。
  bindWinClick();
  // 用户 m11651：初始页签的高亮同样只在 renderCtxWindow 里刷，以回复记录 / 决策记录
  // 打开时三个页签一个都不亮，看不出当前在哪一页；这里补一次。
  document.querySelectorAll("#ctx-window [data-pane]").forEach(function(b){
    b.classList.toggle("on", b.getAttribute("data-pane") === ctxPane);
  });
  paintFromCache();
  load(true);
  setAuto(true);
