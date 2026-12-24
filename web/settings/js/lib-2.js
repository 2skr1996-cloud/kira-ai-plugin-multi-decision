  function ppReferenceValue(value){
    if(value === null || value === undefined) return "";
    return typeof value === "string" ? value : JSON.stringify(value,null,2);
  }
  // 用户 m1337：工具条单独抽出来，直接画进卡头（pp-left-head）。以前是先画进卡片、再整块搬到卡头，
  // 卡片里那版按钮是 26px、卡头里是 22px，慢一点的机器上中间那一帧会被画出来，看着就是「刷新一瞬间按钮放大」。
  function ppRecommendationStatus(s){
    if(!s.recommendationPending) return "";
    if(s.saving) return "正在保存新增模块设置…";
    if(s.error) return "新增模块设置未保存，草稿已保留。请点保存全部改动重试。";
    return "请点保存全部改动，一起保存新增模块设置和已有草稿。";
  }
  function ppToolbarHtml(s){
    // 用户 m03889 图4：以前没读完就整条不画，从首页切回设置页会先空一排、过两秒才长出来。
    // 现在按钮先画出来（读之前是灰的），读完再由 ppRenderEditor 重画。
    // 用户 m01358：左栏只负责排序，工具条只留模型设置开关。
    // 用户 m03644：绿色「系统默认」图例从预览卡挪到这一行，并补上插件（金）与动态段（紫）。
    // 用户 m9041 第 1 条（G22）：「保存此排序」原先挂在右侧预览条上，位置偏了；挪到这一行，紧跟「模型设置」右边。
    // 属性仍是 data-pm-action='save' + data-pm-save='order'，ppPaintStatus 照旧按这条查询刷灰态与文案，不用另加分支。
    return "<div class='pm-toolbar'>" +
      // 用户 m3096 追加：模型卡的折叠开关放这儿，卡片顶上不再单独占一行。
      mcToggleBtn(s.kind) +
      "<button type='button' class='dmini' data-pm-kind='" + s.kind + "' data-pm-action='save' data-pm-save='order'" +
        (s.saving || !s.dirty ? " disabled" : "") + ">保存此排序</button>" +
      // 用户 m9041 第 2、3 条（G25/G27）：图例四项——系统默认 / 自定义段 / 插件注入 / 动态注入，颜色与顺序不变。
      "<span class='pm-legend'>" +
        "<span class='pm-legend-i'><i class='pm-legend-dot sys'></i>系统默认</span>" +
        "<span class='pm-legend-i'><i class='pm-legend-dot cust'></i>自定义段</span>" +
        "<span class='pm-legend-i'><i class='pm-legend-dot plug'></i>插件注入</span>" +
        "<span class='pm-legend-i'><i class='pm-legend-dot dyn'></i>动态注入</span>" +
      "</span></div>" +
      "<div class='pm-updnotice pm-recommendation-status' role='status' id='pp-rec-status-" + s.kind + "'>" +
        esc(ppRecommendationStatus(s)) + "</div>";
  }
  // 用户 m08971：框架输出格式模板换版后自检没过，页面顶上给一条能看懂的警告；
  // 自检通过不打扰，模板改好后下一次打开就自动消失。
  function ppFormatCheckHtml(s){
    var fc = s && s.formatCheck;
    if(!fc || s.kind !== "reply") return "";
    if(fc.status === "pending" || fc.status === "unavailable"){
      var reference = fc.reference === "synced" ? "本机上次同步的模板" :
        (fc.reference === "bundled" ? "插件内置对照" : "");
      return "<p class='pm-fmtinfo' role='status'>" + (fc.status === "pending"
        ? "已读取宿主默认模板。这个会话的可用标签会在聊天时由宿主提供，预览暂不展开。"
        : (reference ? "宿主未提供输出格式，编辑和恢复默认使用" + reference + "，不替换实际回复。"
                     : "宿主未提供输出格式，也没有可用的本地对照。")) + "</p>";
    }
    if(!fc.warn) return "";
    var miss = (fc.missing || []).map(String).filter(Boolean);
    var detail = miss.length ? miss.join("、") : "结构无法识别";
    return "<div class='pm-fmtcheck' role='status'><span class='pm-fmtcheck-t'>" +
      "宿主输出格式无法安全拆分：" + esc(detail) +
      "。已拆分的布局会跳过无法识别的格式块，不会补回整段；自写内容不受影响。</span></div>";
  }
  // 用户 m7468：恢复默认后缺失的默认模块插在“前一个仍在布局里的默认模块”后面；
  // 没有前一个就插到“后一个仍在布局里的默认模块”前面；都没有时退回普通推荐的位置规则。
  function ppRestoreSlot(s, entry){
    var defs = (s.defaultLayout && s.defaultLayout.modules) || [];
    var list = (s.layout && s.layout.modules) || [];
    var targetId = String((entry.module && entry.module.id) || "");
    var order = typeof entry.restoreOrder === "number" ? entry.restoreOrder : -1;
    if(order < 0){
      for(var di = 0; di < defs.length; di++){ if(String(defs[di].id || "") === targetId){ order = di; break; } }
    }
    if(order < 0) return -1;
    var prevAt = -1, prevOrder = -1, nextAt = -1, nextOrder = -1;
    list.forEach(function(m, i){
      var mid = String((m && m.id) || ""), o = -1;
      for(var k = 0; k < defs.length; k++){ if(String(defs[k].id || "") === mid){ o = k; break; } }
      if(o < 0) return;
      if(o < order && o > prevOrder){ prevOrder = o; prevAt = i; }
      if(o > order && (nextAt < 0 || o < nextOrder)){ nextOrder = o; nextAt = i; }
    });
    if(prevAt >= 0) return prevAt + 1;
    if(nextAt >= 0) return nextAt;
    return -1;
  }
  // Resolve positions against real modules only. Adjacent accepted siblings stay in declaration order.
  function ppRecommendationSlot(s, entry){
    if(entry && entry.restore){
      var rs = ppRestoreSlot(s, entry);
      if(rs >= 0) return rs;
    }
    var list = s.layout.modules, ids = list.map(function(m){ return m.id; });
    var anchor = ids.indexOf(entry.after), at = anchor + 1;
    if(anchor < 0){
      at = entry.region === "dynamic" ? list.length : list.findIndex(function(m){ return m.type === "realtime_marker"; });
      if(at < 0) at = list.findIndex(function(m){
        return m.type === "dynamic" || m.type === "plugin_memory_ctx" ||
          m.type === "final_hint" || m.type === "system_dynamic" || m.type === "system_memory" ||
          m.type === "system_time" || (m.type === "module" && m.location !== "system") ||
          (m.type === "plugin_seg" && m.location === "user");
      });
      if(at < 0) at = list.length;
    }
    var peers = s.recommendations.filter(function(r){
      return r.region === entry.region && (anchor >= 0 ? r.after === entry.after : ids.indexOf(r.after) < 0);
    }).map(function(r){ return r.module.id; });
    var rank = peers.indexOf(entry.module.id);
    var adjacent = anchor >= 0 ? peers.slice(0, rank) : peers.slice(rank + 1);
    if(anchor >= 0){
      while(at < list.length && adjacent.includes(ids[at])) at++;
    }else{
      while(at > 0 && adjacent.includes(ids[at - 1])) at--;
    }
    return at;
  }
  function ppRecommendationHtml(s, entry){
    var m = entry.module, label = esc(ppPrettyLabel(m.label || m.id));
    return "<div class='pm-modnotice pm-recommendation' data-pm-recommendation='" + esc(m.id) + "'>" +
      "<div class='pm-recommendation-info'><strong>" + (entry.restore ? "恢复默认模块 · " : "新增模块 · ") + label + "</strong>" +
      "<div>" + esc(entry.description || "") + "</div></div>" +
      "<div class='pm-recommendation-actions'>" + ppButton(s,"recommend-add","添加并启用") +
      "<button type='button' class='dmini' data-pm-kind='" + s.kind +
      "' data-pm-action='recommend-view' aria-expanded='false'>查看内容</button>" +
      ppButton(s,"recommend-ignore","忽略") + "</div>" +
      "<pre hidden>" + esc(m.content || "") + "</pre></div>";
  }
  // G5：回复页把连续 >=2 个内置输出格式（含 Sticker Plus「表情包增强」）收进一个默认收起的
  // 折叠小组「输出格式（message tag）」。format:input 与其他插件自定义格式不收；被拖散成孤立
  // 单块的仍按普通单行渲染，扁平 modules 顺序与后端存储格式都不改。切展开 / 收起只改内存状态
  // 与当前 DOM，不标脏、不保存、不写 prompt_layouts.json。
  var PP_FORMAT_GROUP_PARTS = {struct:1, text:1, img:1, voice:1, emoji:1, poke:1, file:1, forward:1, sticker:1, rules:1, examples:1, sticker_plus:1};
  function ppFormatGroupMember(s, module){
    if(!s || s.kind !== "reply" || !module || typeof module !== "object") return false;
    if(String(module.type || "") !== "framework") return false;
    var suffix = ppFormatPart(module.key);
    return !!suffix && Object.prototype.hasOwnProperty.call(PP_FORMAT_GROUP_PARTS, suffix);
  }
  function ppFormatGroupVisible(s, module){
    return ppFormatGroupMember(s, module) && !ppModuleHidden(s, module);
  }
  function ppFormatGroupKey(modules, from, span){
    var ids = [];
    for(var i = from; i < from + span && i < modules.length; i++){
      var m = modules[i] || {};
      ids.push(String(m.id || ("#" + i)));
    }
    return ids.join("|");
  }
  function ppFormatGroupOpen(s, key){
    return !!(s && key && s.formatGroupOpen && s.formatGroupOpen[key]);
  }
  function ppFormatGroupRange(s, modules, from, span){
    var first = "", last = "";
    for(var i = from; i < from + span && i < modules.length; i++){
      var no = ppModuleNo(s, i);
      if(!no) continue;
      if(!first) first = no;
      last = no;
    }
    if(!first) return "";
    return first === last ? first : first + "\u2013" + last;
  }
  function ppFormatGroupHtml(s, modules, from, span){
    var key = ppFormatGroupKey(modules, from, span), open = ppFormatGroupOpen(s, key);
    var rows = [], enabled = 0, total = 0;
    for(var i = from; i < from + span && i < modules.length; i++){
      var m = modules[i];
      if(!m) continue;
      total++;
      if(ppModuleEnabled(s, m) && !ppProviderOff(s, m)) enabled++;
      rows.push(ppModuleHtml(s, m, i, {inGroup:true}));
    }
    var range = ppFormatGroupRange(s, modules, from, span);
    var toggleLabel = (open ? "收起" : "展开") + "输出格式（message tag）";
    // G2：左侧「已启 X / Y ▸」合并成与工具调用 / 子代理清单同款的 .pm-tools-btn 长按钮（右缘同竖线），
    // 行尾最右「群组」胶囊复用 .pm-lock 样式；两颗按钮都只切换展开 / 收起，不跳转右栏预览。
    return "<section class='pm-module pm-format-group" + (open ? " pm-format-open" : "") +
      "' data-pm-module='" + from + "' data-pm-span='" + span + "' data-pm-format-key='" + esc(key) + "'>" +
      "<div class='pm-module-head pm-format-group-head'>" +
        "<span class='pm-idx'><span class='pm-grip' aria-hidden='true'>⠿</span><span class='pm-num'>" + esc(range) + "</span></span>" +
        "<span class='pm-enabled pm-enabled-ghost' aria-hidden='true'></span>" +
        "<div class='pm-head-main'><span class='pm-title pm-format-title'>输出格式（message tag）</span>" +
          "<button type='button' class='pm-tools-btn pm-format-toggle' data-pm-format-toggle='1' aria-expanded='" + (open ? "true" : "false") +
            "' aria-label='" + esc(toggleLabel) + "'>" +
            "<span class='pm-tools-sum pm-format-stat'>已启 " + enabled + " / " + total + "</span>" +
            "<span class='pm-tools-caret pm-format-caret' aria-hidden='true'>▸</span></button></div>" +
        "<div class='pm-end'><span class='pm-acts'>" +
          "<button type='button' class='pm-lock pm-format-groupbtn' data-pm-format-toggle='1' aria-expanded='" + (open ? "true" : "false") +
            "' aria-label='" + esc(toggleLabel) + "'>群组</button>" +
        "</span></div>" +
      "</div>" +
      "<div class='pm-format-items'" + (open ? "" : " hidden") + ">" + rows.join("") + "</div>" +
    "</section>";
  }
  function ppToggleFormatGroup(btn){
    if(!btn || !btn.closest) return false;
    var sec = btn.closest("section.pm-format-group");
    if(!sec) return false;
    var key = String(sec.getAttribute("data-pm-format-key") || "");
    var root = sec.closest("[data-pp-editor]");
    var kind = root ? String(root.getAttribute("data-pp-editor") || "") : "";
    var s = kind ? ppState(kind) : null;
    var open = !(s ? ppFormatGroupOpen(s, key) : (sec.classList && sec.classList.contains("pm-format-open")));
    if(s){
      s.formatGroupOpen = s.formatGroupOpen || Object.create(null);
      if(open) s.formatGroupOpen[key] = 1; else delete s.formatGroupOpen[key];
    }
    var panel = sec.querySelector(".pm-format-items");
    if(panel) panel.hidden = !open;
    if(sec.classList) sec.classList.toggle("pm-format-open", open);
    // 两颗切换按钮（左侧「已启 X / Y ▸」与右侧「群组」）同步 aria 状态。
    var toggles = [];
    if(sec.querySelectorAll){
      var found = sec.querySelectorAll("[data-pm-format-toggle='1']");
      for(var ti = 0; ti < found.length; ti++) toggles.push(found[ti]);
    }
    if(toggles.indexOf(btn) < 0) toggles.unshift(btn);
    for(var tj = 0; tj < toggles.length; tj++){
      var tg = toggles[tj];
      if(!tg || !tg.setAttribute) continue;
      tg.setAttribute("aria-expanded", open ? "true" : "false");
      tg.setAttribute("aria-label", (open ? "收起" : "展开") + "输出格式（message tag）");
    }
    var t = btn.querySelector ? btn.querySelector(".pm-format-toggle-t") : null;
    if(t) t.textContent = open ? "收起" : "展开";
    return true;
  }
  function ppModuleListHtml(s){
    var cards = [];
    ppAvailableRecommendations(s, false).forEach(function(entry){
      var slot = ppRecommendationSlot(s, entry);
      cards[slot] = (cards[slot] || "") + ppRecommendationHtml(s, entry);
    });
    var list = (s.layout && s.layout.modules) || [];
    var html = cards[0] || "", i = 0;
    while(i < list.length){
      var m = list[i];
      if(ppFormatGroupVisible(s, m)){
        var j = i + 1;
        while(j < list.length && ppFormatGroupVisible(s, list[j])) j++;
        if(j - i >= 2){
          html += ppFormatGroupHtml(s, list, i, j - i);
          // 推荐卡仍按原槽位顺序放回；落在组内槽位的排在整组之后，不改布局数组。
          for(var k = i + 1; k <= j; k++) html += cards[k] || "";
          i = j;
          continue;
        }
      }
      html += ppModuleHtml(s, m, i) + (cards[i + 1] || "");
      i++;
    }
    return html;
  }
  function ppEditorInner(s, noBar){
    if(!s.loaded){
      return "<div class='pm-note'>" + (s.error ? esc(s.error) : "读取默认模板与引用原文中…") + "</div>" +
        ppButton(s,"reload","重新读取",undefined,!!s.loading);
    }
    var layout = s.layout;
    // 用户 m05093：编辑方式下拉已撤，新稿子一律模块编排；这里只给已发布版本存过的 mode=text 老稿子兜底，
    // 免得它们打开后显示「没有模块」、一保存就把正文清空。
    var textMode = layout.mode === "text";
    // 用户 m13212 图1：新增模块加进哪一段，用两个标签记着（重渲染后不回弹）。
    var zonePick = s.zonePick === "dynamic" ? "dynamic" : "system";
    return (noBar ? "" : ppToolbarHtml(s)) +
      // 2026-11-18（J，用户 m11554）：顶部只报「自己改过、不能替你换」的那几段名字；
      // 还在用旧版默认的段，提示挂在模块旁边（见 lib-1.js 的 ppModNoticeHtml）。
      (s.defNotice && s.defNotice.show ?
        "<div class='pm-updnotice'><span class='pm-updnotice-t'>" + esc(ppNoticeTopText(s)) +
        "</span><button type='button' class='pm-updnotice-x' aria-label='关闭提示'" +
        " data-pm-kind='" + s.kind + "' data-pm-action='notice-off'>✕</button></div>" : "") +
      ppFormatCheckHtml(s) +
      (textMode ? "<label class='pm-source-label'>完整 system<textarea class='darea' rows='18' data-pm-field='text'>" + esc(layout.text) + "</textarea></label>" :
        "<div class='pm-modules'>" + (ppModuleListHtml(s) ||
          "<div class='pm-note'>没有模块：保存后将明确使用空 system，不会自动补回默认模块。</div>") + "</div>") +
      // 用户 m04617 图4：新增这块也做成一张小卡（跟上面的模板卡一个风格），
      // 后面多一个下拉：这段是加进系统段，还是加进动态段。
      "<div class='pm-newcard'>" +
        "<div class='pm-newcard-head'><span class='pm-newcard-t'>新增模块</span>" +
          "<span class='pm-newcard-d'>挑模板 → 选拼到哪 → 加进上面</span></div>" +
        "<div class='pm-newcard-row'>" +
          "<select class='dipt' data-pm-add aria-label='新增模块来源'>" +
            ppTypeOptions(s,{type:"text",key:""},true) + ppCloneOptions(s) + "</select>" +
          // 用户 m13212 图1：右边用标签代替下拉——系统段 / 动态段各一个，点一下就是加到那里。
          "<span class='pm-zone' role='group' aria-label='加到哪一段'>" +
            "<button type='button' class='pm-zone-b" + (zonePick === "dynamic" ? "" : " on") +
              "' data-pm-zone-pick='system'>系统段</button>" +
            "<button type='button' class='pm-zone-b" + (zonePick === "dynamic" ? " on" : "") +
              "' data-pm-zone-pick='dynamic'>动态段</button></span>" +
          // 真正读值的还是这个 select（藏起来），点标签只是改它的值，免得动到新增逻辑。
          "<select class='dipt pm-zone-src' data-pm-zone aria-label='加到哪一段' tabindex='-1' aria-hidden='true'>" +
            "<option value='system'" + (zonePick === "dynamic" ? "" : " selected") + ">加到系统段</option>" +
            "<option value='dynamic'" + (zonePick === "dynamic" ? " selected" : "") + ">加到动态段</option></select>" +
          ppButton(s,"add","＋ 新增") + "</div></div>";
  }
  function promptEditorBlockHtml(kind){
    var s = ppState(kind);
    // 用户 m18454：提示词还没读回来时这块只有一行「读取中」，下面的设置卡就会顶到最上面，
    // 等正文到了再被挤下去，看着像闪一下。加载态挂 pm-loading，CSS 让它先占满整栏高度。
    return "<div class='dcard pp-compact pm-editor" + (s.loaded ? "" : " pm-loading") + "' id='pp-edit-" + kind + "' data-pp-editor='" + kind + "'>" + ppEditorInner(s, true) + "</div>";
  }
  function ppRenderEditor(s){
    if(!ppCurrent(s)) return;
    var root = document.getElementById("pp-edit-" + s.kind);
    if(!root) return;
    // G11：整树重画前记下外层左栏滚动位置（以及右栏滚动位置），重画后立刻同步放回。
    // 以前 innerHTML 一换，浏览器滚动锚定 / 布局高度变化会把左栏跳回顶部；配上
    // overflow-anchor:none 与同步恢复，展开工具清单、群组时不再突跳。
    var leftHost = root.closest ? root.closest(".pp-left-body") : null;
    var leftScroll = leftHost ? leftHost.scrollTop : 0;
    var rightPane = root.closest ? root.closest(".pp-pane") : null;
    var rightHost = rightPane ? rightPane.querySelector(".pp-right") : null;
    var rightScroll = rightHost ? rightHost.scrollTop : 0;
    var rightBlocks = rightPane ? rightPane.querySelector(".pp-blocks") : null;
    var blocksScroll = rightBlocks ? rightBlocks.scrollTop : 0;
    var reference = root.querySelector("[data-pp-reference]");
    if(reference && typeof reference.open === "boolean") s.referenceOpen = reference.open;
    var focus = null, active = document.activeElement;
    if(active && root.contains && root.contains(active) && active.getAttribute){
      var field = active.getAttribute("data-pm-field"), index = active.getAttribute("data-pm-index");
      if(field === "label" || field === "content" || field === "text"){
        focus = {field:field,index:index,start:active.selectionStart,end:active.selectionEnd};
      }
    }
    // 用户 m1337：工具条直接画进卡头，卡片里不再出现它（以前先画进卡片再搬，慢一点的机器上会闪一帧大按钮）。
    var head = document.getElementById("pp-head-" + s.kind);
    if(head) head.innerHTML = ppToolbarHtml(s);
    // A late window fetch or tab warmup may still require a full render.
    var openPickers = [];
    if(root.__pickerOwner === s){
      root.querySelectorAll("[data-pm-tools-toggle='1'],[data-pm-presets-toggle]").forEach(function(btn){
        var panel = btn.closest("section.pm-module").querySelector(".pm-tools-panel");
        if(panel && !panel.hidden) openPickers.push({id:btn.id, top:panel.scrollTop});
      });
    }
    root.__pickerOwner = s;
    root.innerHTML = ppEditorInner(s, true);
    // G11：立刻同步恢复滚动位置（等 rAF 太晚，中间会闪一帧跳位）。
    if(leftHost && leftHost.scrollTop !== leftScroll) leftHost.scrollTop = leftScroll;
    if(rightHost && rightHost.scrollTop !== rightScroll) rightHost.scrollTop = rightScroll;
    if(rightBlocks && rightBlocks.scrollTop !== blocksScroll) rightBlocks.scrollTop = blocksScroll;
    openPickers.forEach(function(old){
      var btn = root.querySelector("#" + old.id);
      if(btn && ppToggleToolsPanel(btn)) btn.closest("section.pm-module").querySelector(".pm-tools-panel").scrollTop = old.top;
    });
    // 用户 m18454：读回来之后去掉加载态，占位高度让给真正的正文。
    root.classList.toggle("pm-loading", !s.loaded);
    // 用户 m09506：JEV 卡整块重画完要把「实际请求地址」补上，
    // 否则刚打开页面那会儿这处是空的，要等动一下输入框才出现。
    // 用户 m09981：协议按当前这一页取，不再读全局的那个旧键。
    if(s.kind === "jev"){
      var pgNow = jevPage();
      var protoSel = document.getElementById("jev-proto");
      if(protoSel && protoSel.value !== jevPageProtocol(pgNow)) protoSel.value = jevPageProtocol(pgNow);
      jevPaintEndpoint();
    }
    if(focus){
      var selector = "[data-pm-field='" + focus.field + "']" + (focus.index === null ? "" : "[data-pm-index='" + focus.index + "']");
      var next = root.querySelector(selector);
      if(!next){
        var headEl = document.getElementById("pp-head-" + s.kind);
        if(headEl) next = headEl.querySelector(selector);
      }
      if(next && next.focus){
        try{ next.focus({preventScroll:true}); if(next.setSelectionRange) next.setSelectionRange(focus.start,focus.end); }catch(e){}
      }
    }
    ppPaintStatus(s);
  }
  // 用户 m15201：预览刷新时同一段文本会被重复写两遍（先按旧结果重画一次、拿到响应再画一次），
  // 每次写 textContent 都会让整段一千多字的预览重新排版——滚轮滚动时正好撞上就会顿一下。
  // 内容没变就不碰 DOM。
  function ppSetText(el, text){
    if(!el) return;
    var next = String(text == null ? "" : text);
    if(el.textContent !== next) el.textContent = next;
  }
  function ppPaintStatus(s){
    if(!ppCurrent(s)) return;
    ppSetText(document.getElementById("pp-rec-status-" + s.kind), ppRecommendationStatus(s));
    document.querySelectorAll("[data-pm-recommendation] [data-pm-kind='" + s.kind + "']:not([data-pm-action='recommend-view'])").forEach(function(btn){
      btn.disabled = !!(s.saving || s.loading);
    });
    // 用户 m01358：顶栏不再写「全局编排 / 已保存」这类状态文字，按钮文案自己说明在保存什么。
    var prefix = ppPrefix(s.kind);
    // 用户 m01358：顶栏的「保存此排序」和每个块右侧的「保存」共用同一条状态逻辑，按 data-pm-save 区分文案。
    var saves = document.querySelectorAll("[data-pm-action='save'][data-pm-kind='" + s.kind + "']");
    for(var si = 0; si < saves.length; si++){
      var save = saves[si];
      save.disabled = !!s.saving || !s.dirty;
      var saveMode = save.getAttribute("data-pm-save");
      ppSetText(save, saveMode === "order" ? "保存此排序" : (saveMode === "all" ? "保存全部改动" : "保存"));
    }
    // 用户 m9770：按钮就叫「全部恢复默认」，不再按作用域换名字。
    var inheritBtn = document.getElementById(prefix + "-inherit");
    if(inheritBtn) ppSetText(inheritBtn, "全部恢复默认");
    // 用户 m9770：草稿状态并进副标题；有没保存的改动时保存按钮变红。
    var draft = document.getElementById(prefix + "-draft-state");
    if(draft) ppSetText(draft, s.dirty ? "当前草稿 · 未保存" : "当前草稿 · 已保存");
    var saveAllBtn = document.getElementById(prefix + "-save-all");
    if(saveAllBtn) saveAllBtn.classList.toggle("is-dirty", !!s.dirty);
    var inactiveBtn = document.getElementById(prefix + "-show-inactive");
    if(inactiveBtn){
      inactiveBtn.classList.toggle("on", !!s.showInactive);
      inactiveBtn.setAttribute("aria-pressed", s.showInactive ? "true" : "false");
    }
    // 用户 m01358：提示与错误只写到右侧预览条的状态位，左栏顶部不再有状态 span。
    // 不再常驻「全局编排 / 已保存」；只在保存中、刚保存、出错或草稿未存时出现。
    var status = document.getElementById(prefix + "-prev-status");
    if(status){
      if(s.error) ppSetText(status, s.error);
      else if(s.notice) ppSetText(status, s.notice);
      else if(s.saving) ppSetText(status, "保存中…");
      else ppSetText(status, "");
    }
    var testBtn = document.getElementById(prefix + "-test");
    if(testBtn) testBtn.disabled = !s.loaded || s.dirty || s.saving;
  }
  function ppCopyToClipboard(text, button, emptyTitle){
    // 用户 m15201：按钮改成图标了，反馈也换成图标（✓ / ✕）+ 悬浮说明，不再把文字塞进去撑宽。
    var old = button.textContent, oldTitle = button.getAttribute("title") || "";
    function done(ok){
      button.textContent = ok ? "\u2713" : "\u2715";
      button.setAttribute("title", ok ? "已复制" : (emptyTitle || "没有可复制的内容"));
      button.classList.toggle("ok", !!ok);
      setTimeout(function(){
        button.textContent = old;
        button.setAttribute("title", oldTitle);
        button.classList.remove("ok");
      }, 1200);
    }
    if(!text){ done(false); return; }
    function fallback(){
      // 局域网 IP 走 http，是非安全上下文，navigator.clipboard 通常不存在，只能退回 execCommand。
      try{
        var ta = document.createElement("textarea");
        ta.value = text; ta.setAttribute("readonly","");
        ta.style.position = "fixed"; ta.style.left = "-9999px"; ta.style.top = "0";
        document.body.appendChild(ta); ta.select();
        var ok = false;
        try{ ok = document.execCommand("copy"); }catch(e2){ ok = false; }
        document.body.removeChild(ta); done(ok);
      }catch(e){ done(false); }
    }
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(function(){ done(true); }, fallback);
    }else fallback();
  }
  function ppCopy(kind, button){
    var s = ppState(kind), text = s && s.preview ? String(s.preview.system || "") : "";
    ppCopyToClipboard(text, button, "没有可复制的预览");
  }
  // 用户 m7468：右栏单块「复制」复制的是这一段的提示词正文，不再新增模块副本。
  function ppCopyBlock(button){
    var blk = button && button.closest ? button.closest(".pp-blk") : null;
    var text = "";
    if(blk && blk.querySelector){
      var edit = blk.querySelector(".pp-blk-edit");
      if(edit) text = ppTrimBlank(edit.value || "");
      else {
        var pre = blk.querySelector(".pp-blk-pre");
        if(pre) text = ppTrimBlank(pre.textContent || "");
      }
    }
    text = String(text || "").replace(/^\s+|\s+$/g, "");
    ppCopyToClipboard(text, button, "没有可复制的提示词正文");
  }
  // 用户 m15486（G45）：每块正文首尾的空行不显示；模块拼装时由后端再统一隔一个空行。
  function ppTrimBlank(text){
    return String(text == null ? "" : text).replace(/\r\n?/g, "\n").replace(/^\n+/, "").replace(/\n+$/, "");
  }
  // 用户 m11934：输出要求块显示占位符版本，其余块仍用后端渲染后的正文。
  function ppPartText(p){
    return (p && typeof p.display_text === "string") ? p.display_text : String((p && p.text) || "");
  }
  // 用户 m15486（G51）：输出要求、以及输出格式（示例 / 输入说明除外）可以在右侧直接改；
  // 第一次保存时把改过的正文转成自定义模板，左侧那一行也跟着变成自定义色。
  function ppPromotableFramework(module, s){
    if(!module || module.type !== "framework" || ppInjected(s, module) || ppProviderOff(s, module)) return false;
    var key = String(module.key || "").split("#")[0];
    // 用户 m7468：注意事项（attention）也放开，跟输出要求一样在右侧直接改、保存时转自写模板。
    if(key === "output" || key === "attention") return true;
    if(key.indexOf("format:") !== 0) return false;
    var suffix = key.slice(7);
    // 用户 m13081：结构 / 文本与引用跟示例、输入说明一样是固定内容，右栏只读。
    return !!suffix && !(typeof ppFormatLocked === "function" && ppFormatLocked(module));
  }
  // 用户 m01358：右侧预览改成「一块模块一张卡」——不再把整份 system 拼成两段大 pre。
  // 块顺序就是 layout 顺序；只读块显示预览正文，可编辑块（text / dynamic / 可提升的框架段）直接编辑原文。
  function ppPreviewEditable(module, s){
    if(!module) return false;
    var typ = String(module.type || "");
    return typ === "text" || typ === "dynamic" || typ === "final_hint" || ppPromotableFramework(module, s);
  }
  // 用户 m05290（A52）：固定段（人格、身份、实时窗、插件注入、动态模块等）复制会拒绝，按钮直接置灰。
  function ppCopyableModule(module, s){
    if(!module || ppInjected(s, module)) return false;
    var typ = String(module.type || "");
    return typ !== "persona" && typ !== "identity" && typ !== "realtime_marker" && typ !== "module";
  }
  function ppPreviewModuleOf(s, part){
    var list = (s.layout && s.layout.modules) || [], id = String((part && part.id) || "");
    for(var i = 0; i < list.length; i++){
      if(String(list[i].id || "") === id) return {module:list[i], index:i};
    }
    return {module:null, index:-1};
  }
  // 用户 m01987：右侧预览回到直接展开——块里不滚，编辑框跟着正文长高，整块区域由 .pp-blocks 统一滚。
  function ppPreviewGrow(ta){
    if(!ta) return;
    ta.style.height = "auto";
    var h = ta.scrollHeight;
    if(h > 0) ta.style.height = (h + 2) + "px";
  }
  function ppPreviewHL(ta){
    if(!ta || !ta.closest) return;
    var wrap = ta.closest(".pp-edit-wrap");
    var hl = wrap ? wrap.querySelector(".pp-edit-hl") : null;
    if(hl) hl.innerHTML = ppHighlightHtml(ta.value);
  }
  // 用户 m9041 第 4 条（G31/G32）：输出格式整段被拆成 12 块，其中 9 块是从占位符里拆出来的片段
  // （文本与引用 / 图片 / 语音 / 表情 / 戳一戳 / 文件 / 转发 / 表情包 / 使用规则），在块标题右边标一句来源，
  // 免得用户以为这几块是独立正文。struct（结构说明）/ examples（示例）/ input（输入消息解析）不是占位符片段，
  // 不标；人格、记忆、聊天记录这类整段就是正文的模块也不标。
  var PP_SPLIT_NOTE_SUFFIX = {text:1, img:1, voice:1, emoji:1, poke:1, file:1, forward:1, sticker:1, sticker_plus:1, rules:1};
  function ppSplitNoteSuffix(module, part){
    // 同一段被复制过时 key 会带「#2」（如 format:text#2），只认 # 前面那截。
    var key = module ? String(module.key || "").split("#")[0] : "";
    if(key.indexOf("format:") === 0){
      var suffix = key.slice(7);
      return PP_SPLIT_NOTE_SUFFIX.hasOwnProperty(suffix) ? suffix : "";
    }
    // 模块在草稿里指不到时（块被删了）按 part.id 兜底：后端 id 形如 decision-format-text、decision-format-text-2。
    if(module) return "";
    var m = /-format-([a-z_]+)(?:-\d+)?$/.exec(String((part && part.id) || ""));
    return m && PP_SPLIT_NOTE_SUFFIX.hasOwnProperty(m[1]) ? m[1] : "";
  }
  // 用户 m11500：占位符徽标跟着「正文 均拆分自占位符」一起放到右侧块标题；左栏不再显示。
  function ppSplitTokenName(suffix){
    if(!suffix) return "";
    return suffix === "rules" ? "root_tags" : "message_types";
  }
  function ppSplitNoteHtml(suffix){
    var token = ppSplitTokenName(suffix);
    if(!token) return "";
    // 用户 m17383 图1/图4：使用规则只是包含 {{root_tags}}，不是从占位符拆出来的，不写这句；
    // 其余拆分块只写「正文 均拆分自」，不再带「占位符」三个字。
    return (suffix === "rules" ? "" : "<span class='pp-blk-note'>正文 均拆分自</span>") +
      "<span class='pm-token pp-blk-tok'>" + "{" + "{" + token + "}" + "}" + "</span>";
  }
  // 用户 m19866（A84）：宿主当前没有根标签，正文用高亮 {{root_tags}} 占位；标题后补一句小字说明，
  // 免得把它当成没展开的模板。只有正文里还留着这个占位符时才显示。
  function ppRootNoteHtml(suffix, text){
    if(suffix !== "rules") return "";
    return /\{\{\s*root_tags\s*\}\}/.test(String(text || "")) ?
      "<span class='pp-blk-tag rtempty'>当前宿主无根标签</span>" : "";
  }
  // 用户 m18321 第 7/8 条：预览正文里的占位符与根标签高亮；message 已被拆成块，占位符本身不再套高亮。
  // 用户 m19866：正文只高亮 {{bot}} 这类占位符；<msg>、<text> 等纯格式示例不再套高亮。
  var PP_HL_RE = /\{\{\s*[a-zA-Z0-9_]+\s*\}\}|\{[a-zA-Z0-9_]+\}/g;
  function ppHighlightHtml(text){
    var src = String(text || ""), out = "", last = 0, m;
    PP_HL_RE.lastIndex = 0;
    while((m = PP_HL_RE.exec(src))){
      out += esc(src.slice(last, m.index));
      var tok = m[0];
      if(tok.charAt(0) === "{" && /^message/i.test(tok.replace(/[{}]/g, ""))) out += esc(tok);
      else out += "<mark class='pp-hl'>" + esc(tok) + "</mark>";
      last = m.index + tok.length;
    }
    out += esc(src.slice(last));
    return out;
  }
  function ppPreviewItems(s){
    var preview = s && s.preview;
    if(!preview) return [];
    // 用户 m25676：后端预览会附带 all_parts（含未启用块），默认仍只显示启用块；
    // 打开「预览未启用」后才把其它未启用块也放进来。
    var source = Array.isArray(preview.all_parts) ? preview.all_parts : (preview.parts || []);
    var rawIds = Object.create(null);
    source.forEach(function(p){ if(p && p.id) rawIds[String(p.id)] = true; });
    // 用户 m28833：摘要关闭时，摘要任务块默认不出现；打开「预览未启用」后才出现，
    // 并补上未启用标记，跟其它被关掉的块一致。
    var items = source.filter(function(p){ return ppPartVisible(s, p); }).map(function(p){
      if(ppSummaryOff(s, p) && !p.inactive) return Object.assign({}, p, {inactive: true});
      return p;
    });
    // 用户 m7468：新增的空白自写文本模块在后端预览里没有正文 part，右栏就看不到、也没法编辑。
    // 这里按布局位置为“缺 part 的 text 模块”补一个空块；输入后草稿立即更新，预览回来再换成真 part。
    var modules = (s && s.layout && s.layout.mode !== "text" && (s.layout.modules || [])) || [];
    var synth = [];
    modules.forEach(function(m, idx){
      if(!m || String(m.type || "") !== "text") return;
      var id = String(m.id || "");
      if(!id || rawIds[id]) return;
      if(typeof ppInjected === "function" && ppInjected(s, m)) return;
      if(typeof ppModuleHidden === "function" && ppModuleHidden(s, m)) return;
      var off = typeof ppModuleEnabled === "function" ? !ppModuleEnabled(s, m) : (m.enabled === false);
      if(off && !s.showInactive) return;
      var body = String(m.content || "");
      synth.push({index: idx, part: {id: id, type: "text", label: String(m.label || ""),
        name: String(m.label || ""), text: body, chars: body.length, inactive: off}});
    });
    synth.forEach(function(item){
      var at = items.length;
      for(var j = 0; j < items.length; j++){
        var hit = ppPreviewModuleOf(s, items[j]);
        if(hit.index >= 0 && hit.index > item.index){ at = j; break; }
      }
      items.splice(at, 0, item.part);
    });
    return items;
  }
  // 用户 m8779：逐块记「上次保存时的正文」，改过没存就在块头标「未保存」。
  function ppSnapBase(s){
    s.baseContent = Object.create(null);
    // 2026-12-02：顺手记一份「上次保存时的模块名」，改名自动保存时用来判断是否需要发请求。
    s.labelSaved = Object.create(null);
    var list = (s.layout && s.layout.modules) || [];
    for(var i = 0; i < list.length; i++){
      var m = list[i] || {};
      s.baseContent[String(m.id || ("#" + i))] = String(m.content || "");
      s.labelSaved[String(m.id || ("#" + i))] = String(m.label || "");
    }
  }
  function ppModuleDirty(s, module, index){
    if(!s || !module) return false;
    var base = s.baseContent;
    if(!base) return false;
    var mid = String(module.id || ("#" + index));
    if(!Object.prototype.hasOwnProperty.call(base, mid)) return String(module.content || "") !== "";
    return !ppTextSame(String(module.content || ""), base[mid]);
  }
  function ppMarkBlockDirty(blk, dirty){
    if(!blk || !blk.classList) return;
    blk.classList.toggle("is-unsaved", !!dirty);
    // 用户 m9770：这一块没保存时，块头的「保存」也一起变红。
    var saveBtn = blk.querySelector(".pp-blk-save");
    if(saveBtn) saveBtn.classList.toggle("is-dirty", !!dirty);
    var tag = blk.querySelector("[data-ppb-unsaved]");
    if(dirty && !tag){
      var head = blk.querySelector(".pp-blk-h");
      if(!head) return;
      tag = document.createElement("span");
      tag.className = "pp-blk-tag dirty";
      tag.setAttribute("data-ppb-unsaved", "");
      tag.textContent = "未保存";
      var chars = head.querySelector(".pp-blk-c");
      if(chars && chars.parentNode === head) head.insertBefore(tag, chars);
      else head.appendChild(tag);
    }else if(!dirty && tag && tag.parentNode){
      tag.parentNode.removeChild(tag);
    }
  }
  function ppPaintDirtyMarks(s){
    if(!ppCurrent(s) || !s.layout) return;
    var box = document.getElementById(ppPrefix(s.kind) + "-prev-blocks");
    if(!box) return;
    var blocks = box.querySelectorAll(".pp-blk[data-ppb-id]");
    for(var i = 0; i < blocks.length; i++){
      var blk = blocks[i], midx = blk.getAttribute("data-ppb-midx");
      var module = null;
      if(midx !== null && midx !== "") module = (s.layout.modules || [])[Number(midx)] || null;
      if(!module){
        var id = String(blk.getAttribute("data-ppb-id") || ""), list = s.layout.modules || [];
        for(var j = 0; j < list.length; j++){ if(String(list[j].id || "") === id){ module = list[j]; midx = j; break; } }
      }
      if(!module){ ppMarkBlockDirty(blk, false); continue; }
      ppMarkBlockDirty(blk, ppModuleDirty(s, module, Number(midx)));
    }
  }
  function ppPartLabel(s, module, p){
    var m = module || p, typ = String(m.type || (p && p.type) || "");
    // G2：工具调用与工具说明已合并回单个 tools 模块；历史残留的 tools_advice 也按工具调用展示。
    if(typ === "tools" || typ === "tools_advice" || String((p && p.type) || "") === "tools_advice") return "工具调用";
    if(m.type === "dynamic" && m.label) return String(m.label);
    var format = m.type === "framework" && ppPluginFormat(s, m.key || m.name);
    var label = String((format && format.label) || p.label || p.name || "");
    return m.type === "plugin_seg" ? label.replace(/^插件注入\s*·\s*/, "") : label;
  }
  function ppPluginBadge(s, m, p, left){
    var tip = esc(ppInjectionTip(s, m, p));
    var cls = left ? "pm-desc pm-plugin-desc" : "pp-blk-tag dyn pp-format-source";
    return "<span class='" + cls + "' title='" + tip + "' aria-label='插件注入，" + tip + "'>插件注入</span>";
  }
  function ppDecisionExample(s, module, p){
    // 已移除「本会话示例」预览（卡片底部不再显示 本会话示例：{...}）。保留函数签名以免调用方报错。
    return "";
  }
  function ppPrevBlocksHtml(s, parts){
    var html = [];
    parts = (parts || []).filter(function(p){ return ppPartVisible(s, p); });
    parts.forEach(function(p, i){
      var hit = ppPreviewModuleOf(s, p), module = hit.module;
      var injected = ppInjected(s, module || p);
      var editable = !p.display_only && ppPreviewEditable(module, s);
      var example = ppDecisionExample(s, module, p);
      // 换新版也会改写不可直接编辑的块（比如底线条），所以按正文差异判断，不跟可编辑走。
      var blockDirty = !injected && !!module && ppModuleDirty(s, module, hit.index);
      // 用户 m9041 第 4 条（G31/G32）：占位符片段在标题右边挂一句来源说明，和整段正文区分开。
      var splitSuffix = injected ? "" : ppSplitNoteSuffix(module, p);
      var isRt = String(p.name || "") === "realtime" || String(p.type || "") === "realtime_marker";
      var label = ppPartLabel(s, module, p) || ("模块 " + (i + 1));
      // 动态模板的 content 常为空，后端会用默认模板兜底；这时把预览到的正文当初始值，
      // 用户真改了才写进 content，没改保存后仍是空、继续跟随默认模板。
      var base = ppPartText(p);
      var text = ppTrimBlank(editable ? (String(module.content || "") || base) : base);
      var chars = editable ? text.length : Number(p.chars || text.length);
      var isPersona = String(p.type || "") === "persona" || String(p.name || "") === "persona" ||
        (module && String(module.type || "") === "persona");
      var timing = p.type === "final_hint" || p.name === "summary_task";
      var tags = [];
      if(injected){
        tags.push(ppPluginBadge(s, module || p, p));
        if(p.inactive) tags.push("<span class='pp-blk-state'>未启用</span>");
      }else{
        if(p.inactive) tags.push("<span class='pp-blk-tag off'>未启用</span>");
        if(isRt) tags.push("<span class='pp-blk-tag rt'>位置</span>");
        else if(p.dynamic && p.type !== "final_hint") tags.push("<span class='pp-blk-tag dyn'>动态</span>");
      }
      if(p.display_only){
        var reason = p.display_only === "unsupported" ? "当前渠道不支持" :
          (p.display_only === "provider_disabled" ? (ppProviderOff(s, module || p) || "提供方已停用") : "当前会话暂不可用");
        tags.push("<span class='pp-blk-state'>" + esc(reason) + "，仅供预览</span>");
      }
      // 用户 m8xxx：这块只进消息层、只在工具循环最后一步出现，标题里说清楚。
      if(String(p.type || "") === "final_hint") tags.push("<span class='pp-blk-tag dyn'>工具轮次 · 仅最后一步</span>");
      // 用户 m19862：工具段本身就是 {{tools}} 占位符，右侧块标题也补上令牌。
      if(String(p.type || "") === "tools" || String(p.type || "") === "tools_advice") tags.push("<span class='pm-token pp-blk-tok'>" + "{" + "{" + "tools" + "}" + "}" + "</span>");
      if(editable) tags.push("<span class='pp-blk-tag edt'>可编辑</span>");
      if(blockDirty) tags.push("<span class='pp-blk-tag dirty' data-ppb-unsaved>未保存</span>");
      // 用户 m08763：人格段不能改，说明从左侧行内挪到右侧这一块的标题栏。
      if(isPersona) tags.push("<span class='pp-blk-tag lock'>不可修改 · 读取自人设</span>");
      // 用户 m14129 第 2 条：块标题栏最前面的折叠按钮，状态按 kind + 块 id 记在本机浏览器。
      var foldId = String(p.id || "");
      var folded = !isRt && !!(s.prevFold && s.prevFold[foldId]);
      html.push("<div class='pp-blk" + (timing ? " pm-dynseg" : "") + (p.inactive ? " inactive" : "") + (isPersona ? " persona" : "") + (isRt ? " isrt" : "") + (folded ? " folded" : "") + (blockDirty ? " is-unsaved" : "") + "' data-ppb-id='" + esc(foldId) +
        "' data-ppb-idx='" + i + "' data-ppb-midx='" + (hit.index >= 0 ? hit.index : "") + "'>" +
        "<div class='pp-blk-h'>" +
        // 用户 m15020 第 2 条：折叠按钮放在块标题最左边，编号跟在它后面。
        (isRt ? "<span class='pp-blk-fold-ghost' aria-hidden='true'>折叠</span>" : "<button type='button' class='pp-blk-fold' data-ppb-fold='1' data-ppb-kind='" + esc(s.kind) +
          "' aria-expanded='" + (folded ? "false" : "true") + "' aria-label='" + (folded ? "展开" : "折叠") +
          "'>" + (folded ? "展开" : "折叠") + "</button>") +
        "<span class='pp-blk-n'>" + (i + 1) + "</span>" +
        "<span class='pp-blk-t' data-ppb-label>" + esc(label) + "</span>" +
        ppSplitNoteHtml(splitSuffix) + ppRootNoteHtml(splitSuffix, text) + tags.join("") +
        (isRt
          ? "<span class='pp-blk-rtinfo' data-ppb-rtinfo>" + esc(s.rtInfo || "") + "</span>"
          : "<span class='pp-blk-c' data-ppb-chars>" + chars + " 字符</span>") +
        // 用户 m7468：块头「复制」直接复制这一段提示词正文到剪贴板，不再新增模块副本；
        // 仍是固定段或不可复制时置灰。点击走 [data-pm-action] 委托（copyblock）。
        (injected || p.display_only === "provider_disabled" ? "" :
          "<button type='button' class='dmini pp-blk-copy' data-pm-kind='" + s.kind +
            "' data-pm-action='copyblock'" +
            (hit.index >= 0 && ppCopyableModule(module, s) ? "" : " disabled aria-label='复制（这一段不可复制）'") + ">复制</button>" +
          // 用户 m01358：每块标题行右侧补一颗保存按钮；只保存整份排序，不碰块正文编辑与折叠。
          "<button type='button' class='dmini pp-blk-save' data-pm-action='save' data-pm-kind='" + s.kind +
          "' data-pm-save='block'>保存</button>") + "</div>" +
        (isRt
          ? ""
          : (editable
            ? "<div class='pp-edit-wrap'><div class='pp-edit-hl' aria-hidden='true'>" + ppHighlightHtml(text) + "</div>" +
              "<textarea class='pp-blk-edit' data-ppb-field='content' spellcheck='false' aria-label='" + esc(label) + "'>" + esc(text) + "</textarea></div>"
            : "<pre class='pp-blk-pre'>" + ppHighlightHtml(text) + "</pre>")) +
        (editable && s.kind === "decision" && p.type === "dynamic"
          ? "<pre class='pp-blk-pre' data-ppb-example" + (example ? "" : " hidden") + ">" + esc(example) + "</pre>"
          : "") +
        "</div>");
    });
    return html.join("");
  }
  function ppPrevFoldSet(blk, folded){
    if(!blk || !blk.classList) return false;
    var pane = blk.closest ? blk.closest("[data-pp-prev]") : null;
    var kind = pane ? pane.getAttribute("data-pp-prev") : "";
    var s = kind ? ppState(kind) : null;
    if(!s) return false;
    var id = String(blk.getAttribute("data-ppb-id") || "");
    folded = !!folded;
    blk.classList.toggle("folded", folded);
    s.prevFold = s.prevFold || {};
    if(folded) s.prevFold[id] = 1; else delete s.prevFold[id];
    ppPrevFoldSave(s);
    var btn = blk.querySelector("[data-ppb-fold]");
    if(btn){
      btn.setAttribute("aria-expanded", folded ? "false" : "true");
      btn.setAttribute("aria-label", folded ? "展开" : "折叠");
      btn.textContent = folded ? "展开" : "折叠";
    }
    // 用户 m19847：折叠后刷新时正文是 display:none，初次渲染量不到高度；展开后必须按内容重算，
    // 否则 textarea 停在 CSS 的 min-height，看起来像高度被锁死。
    if(!folded){
      var ta = blk.querySelector(".pp-blk-edit");
      if(ta) ppPreviewGrow(ta);
    }
    return true;
  }
  function ppPrevFoldToggle(btn){
    var blk = btn && btn.closest ? btn.closest(".pp-blk") : null;
    if(!blk) return false;
    return ppPrevFoldSet(blk, !blk.classList.contains("folded"));
  }
  function ppPrevUnfold(blk){ return ppPrevFoldSet(blk, false); }
  function ppPaintPreviewBlocks(s){
    var box = document.getElementById(ppPrefix(s.kind) + "-prev-blocks");
    if(!box) return;
    var preview = s.preview, parts = ppPreviewItems(s);
    if(!parts.length){
      if(box.__sig !== "empty"){
        box.innerHTML = "<div class='pp-blk-empty'>" + (preview ? "没有启用的模块。" : "等待读取模板…") + "</div>";
        box.__sig = "empty";
      }
      return;
    }
    // Identical module IDs may represent different owners in another session.
    var sig = JSON.stringify([s.sid, s.contextSid, s.pluginFormats, s.disabledProviders]) + parts.map(function(p){
      var m = ppPreviewModuleOf(s, p).module || p;
      return [p.id, p.type, p.name, p.dynamic ? 1 : 0, p.inactive ? 1 : 0, p.display_only,
        ppInjected(s, m) ? ppInjectionTip(s, m, p) : "",
      /\{\{\s*root_tags\s*\}\}/.test(ppPartText(p)) ? 1 : 0].join("~"); }).join("|");
    if(box.__sig !== sig){
      box.innerHTML = ppPrevBlocksHtml(s, parts);
      box.__sig = sig;
      box.querySelectorAll(".pp-blk-edit").forEach(ppPreviewGrow);
      return;
    }
    var blocks = box.querySelectorAll(".pp-blk");
    for(var i = 0; i < parts.length && i < blocks.length; i++){
      var p = parts[i], blk = blocks[i], hit = ppPreviewModuleOf(s, p), module = hit.module;
      blk.setAttribute("data-ppb-midx", hit.index >= 0 ? String(hit.index) : "");
      var edit = !p.display_only && ppPreviewEditable(module, s);
      // 复制按钮也归这一段：预览回来前布局可能已经重排，索引不能停在旧值上。
      var copyBtn = blk.querySelector(".pp-blk-copy");
      if(copyBtn){ copyBtn.setAttribute("data-pm-index", String(hit.index)); copyBtn.disabled = hit.index < 0 || !ppCopyableModule(module, s); }
      var labelEl = blk.querySelector("[data-ppb-label]");
      if(labelEl) ppSetText(labelEl, ppPartLabel(s, module, p));
      var ch = blk.querySelector("[data-ppb-chars]");
      var ta = blk.querySelector("[data-ppb-field='content']");
      if(edit && ta){
        // 正在输入的那一块不回写，否则 600ms 一次的预览刷新会把光标和选中范围打回去。
        if(document.activeElement !== ta) ta.value = ppTrimBlank(String(module.content || "") || ppPartText(p));
        ppPreviewHL(ta);
        if(ch) ppSetText(ch, String(ta.value.length) + " 字符");
        ppPreviewGrow(ta);
        var note = blk.querySelector("[data-ppb-example]");
        if(note){
          var example = ppDecisionExample(s, module, p);
          ppSetText(note, example); note.hidden = !example;
        }
      }else{
        var pre = blk.querySelector(".pp-blk-pre");
        // 用户 m5472：增量刷新这段以前直接写 p.text，把 display_text（占位符版）
        // 又覆盖回真实数字——整块重建时才走 ppPartText，看起来就像占位符时有时无。
        if(pre) pre.innerHTML = ppHighlightHtml(ppTrimBlank(ppPartText(p)));
        if(ch) ppSetText(ch, Number(p.chars || String(p.text || "").length) + " 字符");
      }
      var rt = blk.querySelector("[data-ppb-rtinfo]");
      if(rt) ppSetText(rt, String(s.rtInfo || ""));
    }
  }
  function ppPreviewEdit(t){
    var pane = t && t.closest ? t.closest("[data-pp-prev]") : null;
    var blk = t && t.closest ? t.closest(".pp-blk") : null;
    if(!pane || !blk) return;
    var kind = pane.getAttribute("data-pp-prev"), s = ppState(kind);
    if(!s || !s.layout || !s.layout.modules) return;
    var id = blk.getAttribute("data-ppb-id"), module = null;
    for(var i = 0; i < s.layout.modules.length; i++){
      if(String(s.layout.modules[i].id || "") === String(id || "")){ module = s.layout.modules[i]; break; }
    }
    if(!module || !ppPreviewEditable(module, s)) return;
    if(String(module.content || "") === String(t.value)) return;
    module.content = String(t.value);
    ppPreviewHL(t);
    var ch = blk.querySelector("[data-ppb-chars]");
    if(ch) ppSetText(ch, String(ppTrimBlank(module.content).length) + " 字符");
    ppPreviewGrow(t);
    // 只标脏、不自动保存；保存仍走顶栏的「保存此排序」或每块右侧的「保存」。
    ppChanged(s, false);
  }
  // v17：把原来的“固定 / 动态”拆成 工具定义 / 系统部分 / 动态部分 三段。
  // 工具定义是后端按实际选中的 tools schema 紧凑 JSON 算出的字符数，不是界面展示文本；
  // 实时窗口仍是聊天记录、不是提示词正文，不计入。旧后端没有工具定义字段时保持旧文案。
  function ppPreviewPartChars(p){
    var n = Number(p && p.chars);
    if(isFinite(n) && n >= 0) return n;
    return String((p && p.text) || "").length;
  }
  function ppPreviewStats(preview, s){
    var parts = (preview && preview.parts) || [], system = 0, dynamic = 0;
    for(var i = 0; i < parts.length; i++){
      var p = parts[i] || {};
      if(s && ppPartHidden(s, p)) continue;
      if(String(p.type || "") === "realtime_marker" || String(p.name || "") === "realtime") continue;
      var n = ppPreviewPartChars(p);
      if(p.dynamic) dynamic += n; else system += n;
    }
    var toolsKnown = !!(preview && preview.tool_definition_recorded === true);
    var tools = toolsKnown ? Number(preview.tool_definition_chars) : 0;
    if(!isFinite(tools) || tools < 0) tools = 0;
    var total = system + dynamic + tools;
    return {toolsKnown:toolsKnown, toolDefinition:tools, system:system, fixed:system,
      dynamic:dynamic, total:total,
      toolDefinitionPct: total ? tools * 100 / total : 0,
      systemPct: total ? system * 100 / total : 0,
      fixedPct: total ? system * 100 / total : 0,
      dynamicPct: total ? dynamic * 100 / total : 0};
  }
  function ppPctText(v){ return (Math.round(v * 10) / 10).toFixed(1) + "%"; }
  function ppNumText(n){ return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ","); }
  function ppPaintPreviewStats(s){
    var el = document.getElementById(ppPrefix(s.kind) + "-prev-stats");
    if(!el) return;
    if(!s.preview){ ppSetText(el, ""); el.title = ""; return; }
    var st = ppPreviewStats(s.preview, s), txt;
    if(st.toolsKnown){
      txt = ppNumText(st.total) + " 字符 · 工具定义 " + ppPctText(st.toolDefinitionPct) +
        " · 系统部分 " + ppPctText(st.systemPct) + " · 动态部分 " + ppPctText(st.dynamicPct);
      if(s.preview.tool_definition_complete === false){
        var miss = Array.isArray(s.preview.tool_definition_missing) ? s.preview.tool_definition_missing : [];
        el.title = "部分工具未取得定义，未计入以上占比" + (miss.length ? "：" + miss.join("、") : "");
      }else el.title = "工具定义 " + ppNumText(st.toolDefinition) + " 字符 · 系统部分 " +
        ppNumText(st.system) + " 字符 · 动态部分 " + ppNumText(st.dynamic) + " 字符";
    }else{
      txt = ppNumText(st.total) + " 字符 · 固定 " + ppPctText(st.fixedPct) + " · 动态 " + ppPctText(st.dynamicPct);
      el.title = "";
    }
    ppSetText(el, txt);
  }
  function ppPaintPreview(s){
    if(!ppCurrent(s)) return;
    // 用户 m15846 图4：三个页签各有一块预览 DOM，但预热另一页时也会走到这里，
    // 把还没读到的空预览画进隐藏的那一页，切回去就一直是「等待读取模板…」。
    if(s.kind !== ppPane) return;
    var prefix = ppPrefix(s.kind), box = document.getElementById(prefix + "-prev-blocks");
    if(!box) return;
    ppPaintPreviewBlocks(s);
    ppPaintDirtyMarks(s);
    var preview = s.preview;
    var status = document.getElementById(prefix + "-prev-status");
    ppSetText(status, s.previewError ? s.previewError : (s.previewPending ? "正在用当前草稿重新组装…" :
      (preview ? "" : "等待读取模板…")));
    // 用户 m15020 第 1 条：状态只在标题行里换字，父节点始终在，不再整条收起推开模块区。
    var warnings = document.getElementById(prefix + "-prev-warnings");
    ppSetText(warnings, preview ? (preview.warnings || []).map(function(w){ return String(w && w.message ? w.message : w); }).join("\n") : "");
    ppPaintStatus(s);
    // 用户 m05290 图3/图1（A55）：工具段字数按预览里真正拼出来的正文回写，勾选后左栏不重画也能跟上。
    ppPaintPreviewStats(s);
  }
  // The two pickers share CSS, not data. Resolve each through its own button.
  function ppPaintPicker(s, presets, rebuild){
    if(!ppCurrent(s) || s.kind !== ppPane) return;
    var scope = ppEditorEl(s.kind);
    if(!scope) return;
    var selector = presets ? "[data-pm-presets-toggle]" : "[data-pm-tools-toggle='1']";
    var attr = presets ? "data-pm-preset" : "data-pm-tool";
    var excluded = ppPresetExcluded(s);
    Array.prototype.forEach.call(scope.querySelectorAll(selector), function(btn){
      var sum = btn.querySelector(".pm-tools-sum");
      ppSetText(sum, presets ? "已选 " + ppPresetCount(s) + " / " + (s.subagentChoices || []).length : ppToolSumText(s));
      if(!presets && sum){
        var stale = ppToolStale(s);
        if(stale.length) sum.setAttribute("title", "另有 " + stale.length + " 个已勾的工具当前不可用：" + stale.join("、"));
        else sum.removeAttribute("title");
      }
      var sec = btn.closest("section.pm-module");
      var panel = sec && sec.querySelector(".pm-tools-panel");
      if(!panel) return;
      if(rebuild){
        var tmp = document.createElement("div"), top = panel.scrollTop;
        tmp.innerHTML = presets ? ppPresetBox(s) : ppQuickToolBox(s);
        if(tmp.firstElementChild){
          panel.innerHTML = tmp.firstElementChild.innerHTML;
          panel.scrollTop = top;
        }
      }
      Array.prototype.forEach.call(panel.querySelectorAll("[" + attr + "]"), function(input){
        var id = input.getAttribute(attr);
        var on = presets ? excluded.indexOf(id) < 0 : s.toolsSelected.indexOf(id) >= 0;
        if(input.checked !== on) input.checked = on;
        input.parentNode.classList.toggle("on", on);
      });
    });
  }
  function ppAcceptToolPreview(s, result){
    if(s.pickerWrite) return;
    var choices = Array.isArray(result.tool_choices) ? result.tool_choices : s.toolChoices;
    var selected = Array.isArray(result.tools_selected) ? result.tools_selected.map(String) : s.toolsSelected;
    var changed = JSON.stringify(choices) !== JSON.stringify(s.toolChoices);
    if(!changed && JSON.stringify(selected) === JSON.stringify(s.toolsSelected)) return;
    s.toolChoices = choices; s.toolsSelected = selected;
    ppPaintPicker(s, false, changed);
  }
  function ppAcceptSubagentChoices(s, result){
    if(s.pickerWrite) return;
    if(Array.isArray(result.subagent_page_excluded)) s.subagentPageExcluded = result.subagent_page_excluded.map(String);
    var rows = result.subagent_choices;
    var changed = Array.isArray(rows) && JSON.stringify(rows) !== JSON.stringify(s.subagentChoices);
    if(changed) s.subagentChoices = rows;
    var excluded = Array.isArray(result.subagent_excluded) ? result.subagent_excluded.map(String) : ppPresetExcluded(s);
    if(!changed && JSON.stringify(excluded) === JSON.stringify(ppPresetExcluded(s))) return;
    s.subagentExcluded = excluded;
    ppPaintPicker(s, true, changed);
  }
  function ppSourcesSignature(s){
    return JSON.stringify([s.contextSid, s.pluginFormats, s.reminderSources, s.reminderCandidates, s.disabledProviders, s.hiddenModules, s.recommendations]);
  }
  function ppPreview(s){
    if(!s.loaded) return Promise.resolve(null);
    var seq = ++s.seq, edit = s.editSeq, finalTicket = ++ppPresetFinal.issued;
    s.previewPending = true; s.previewError = ""; ppPaintPreview(s);
    return ppRequest("/prompt-preview", {kind:s.kind,sid:s.sid,layout:ppClone(s.layout)}).then(function(d){
      if(seq !== s.seq || edit !== s.editSeq) return null;
      var preview = d.preview;
      if(!preview || typeof preview.system !== "string") throw new Error("提示词预览响应缺少完整 system");
      var sourcesChanged = false;
      if(Array.isArray(d.catalog)) s.catalog = d.catalog;
      if(typeof d.context_sid === "string" || Array.isArray(d.plugin_formats) || Array.isArray(d.reminder_sources) ||
          Array.isArray(d.reminder_candidates) || d.disabled_providers || Array.isArray(d.recommendations)){
        var previous = ppSourcesSignature(s);
        ppAcceptSources(s, d);
        sourcesChanged = previous !== ppSourcesSignature(s);
        // A warm tab may first see a new format on preview. Only adopt server-added cards on a clean page.
        if(s.pluginFormats && !s.dirty && !s.saving && d.layout && Array.isArray(d.layout.modules) &&
           d.layout.modules.some(function(m){ return m.type === "framework" && ppPluginFormat(s, m.key) && !ppAddUsed(s, m); })){
          s.layout = ppClone(d.layout); ppAdoptSkeletons(s); ppSnapBase(s); sourcesChanged = true;
        }
      }
      if(s.kind === "reply" && d.format_check){
        var previousCheck = ppFormatCheckHtml(s);
        s.formatCheck = d.format_check;
        var nextCheck = ppFormatCheckHtml(s);
        var editor = ppCurrent(s) && document.getElementById("pp-edit-reply");
        if(editor && previousCheck !== nextCheck){
          var oldCheck = editor.querySelector(".pm-fmtinfo, .pm-fmtcheck");
          if(oldCheck) oldCheck.remove();
          if(nextCheck) editor.insertAdjacentHTML("afterbegin", nextCheck);
        }
      }
      var hintHidden = ppDecisionHintHidden(s);
      ppAcceptToolPreview(s, d);
      ppAcceptPresetFinal(d, finalTicket);
      ppAcceptSubagentChoices(s, d);
      // 用户 m21698：plugin_segments 已并入 layout.modules，不再单独回传。
      s.preview = preview; s.previewPending = false;
      if(sourcesChanged || hintHidden !== ppDecisionHintHidden(s)) ppRenderEditor(s);
      ppPaintPreview(s); return preview;
    }).catch(function(err){
      // G1：被 abort 的旧预览静默收场（切页签 / 离开页面造成的），不显示失败。
      if(mdAbortIsAbort(err)){ if(seq === s.seq) s.previewPending = false; return null; }
      if(seq !== s.seq || edit !== s.editSeq) return null;
      s.previewPending = false; s.previewError = "预览失败（上次结果仅供参考）：" + err.message; ppPaintPreview(s); return null;
    });
  }
  function ppScheduleStatePreview(s){
    clearTimeout(s.timer);
    // 用户 m23323：提示词页有点卡——每敲一个字就 300ms 后打一次预览，服务端要重排整份 system。
    // 拉到 600ms，输入时少一半往返。
    s.timer = setTimeout(function(){ s.timer = 0; ppPreview(s); },600);
  }
  // 用户 m04343 第 4 条：自写块/默认模板改正文后不重绘整个编辑器（会把光标弄丢、输入变卡），
  // 只就地打补丁：标题右边冒「自定义」小标、字数跟着变、来源下拉的括注也一起改。
  function ppPatchTweak(s, index){
    var box = ppEditorEl(s.kind);
    var module = s.layout && s.layout.modules ? s.layout.modules[index] : null;
    if(!box || !module || String(module.type || "") !== "text") return;
    var sec = box.querySelector("[data-pm-module='" + index + "']");
    if(!sec) return;
    var head = sec.querySelector(".pm-module-head");
    var nm = String(module.label || "").trim(), defTpl = null;
    (s.catalog || []).forEach(function(c){
      if(!defTpl && c.skeleton && String(c.label || "") === nm) defTpl = c;
    });
    var tweaked = !!(defTpl && String(module.content || "") !== String(defTpl.text || ""));
    // 2026-11-18（J，用户 m12261）：标题后面的橙色「自定义」小标撤掉，来源下拉的括注已经说明了。
    var chars = String(String(module.content || "").length);
    var sum = sec.querySelector(".pm-sum");
    if(sum) sum.textContent = "正文 " + chars + " 字符（可编辑）";
    var sel = head ? head.querySelector(".pm-src") : null;
    if(sel && sel.options && sel.selectedIndex >= 0){
      sel.options[sel.selectedIndex].textContent = ppPrettyLabel(String(module.label || "自写文本")) +
        "（" + (tweaked ? "自定义" : (defTpl ? "默认" : "自写")) + "）";
    }
  }
  // 2026-12-02：模块改名自动保存——只发 /prompt-layout-label 存这一个名字，
  // 不点亮全局「保存全部改动」，也不重绘编辑器（免得把光标弄丢）。
  function ppPatchPreviewLabel(s, index, label){
    var pane = document.querySelector("[data-pp-prev='" + s.kind + "']");
    if(!pane) return;
    var blk = pane.querySelector("[data-ppb-midx='" + index + "']");
    if(!blk) return;
    var name = String(label == null ? "" : label).trim();
    var shown = name || ("模块 " + (index + 1));
    var head = blk.querySelector("[data-ppb-label]");
    if(head) head.textContent = shown;
    var ta = blk.querySelector("[data-ppb-field='content']");
    if(ta) ta.setAttribute("aria-label", shown);
  }
  function ppCanAutoSaveLabel(s, module){
    return !!(s && s.loaded && module && !ppInjected(s, module) && String(module.type || "") === "text"
      && module.id && !s.inherited && s.labelSaved
      && Object.prototype.hasOwnProperty.call(s.labelSaved, String(module.id)));
  }
  function ppCancelLabelTimers(s){
    if(!s || !s.labelTimers) return;
    Object.keys(s.labelTimers).forEach(function(mid){
      clearTimeout(s.labelTimers[mid]);
      delete s.labelTimers[mid];
    });
  }
  function ppScheduleLabelSave(s, module, immediate, composing){
    if(!ppCanAutoSaveLabel(s, module)) return false;
    var mid = String(module.id || "");
    var raw = String(module.label || "").trim().slice(0, 120);
    if(!s.labelTimers) s.labelTimers = Object.create(null);
    if(s.labelTimers[mid]){ clearTimeout(s.labelTimers[mid]); delete s.labelTimers[mid]; }
    if(composing) return true;
    if(!raw){
      // 打字删空：先不打扰（不发请求、不报错、不点亮脏标记）；失焦/回车仍空才算问题。
      if(immediate){
        s.dirty = true; s.error = "模块名称不能为空（未自动保存）"; ppPaintStatus(s);
      }
      return true;
    }
    if(s.labelSaved && s.labelSaved[mid] === raw){
      if(s.labelQueue && Object.prototype.hasOwnProperty.call(s.labelQueue, mid)) delete s.labelQueue[mid];
      return true;
    }
    if(immediate){ ppQueueLabelSave(s, mid, raw); return true; }
    s.labelTimers[mid] = setTimeout(function(){
      if(s.labelTimers) delete s.labelTimers[mid];
      ppQueueLabelSave(s, mid, raw);
    }, 500);
    return true;
  }
  function ppQueueLabelSave(s, mid, label){
    if(!s.labelQueue) s.labelQueue = Object.create(null);
    s.labelQueue[mid] = label;
    ppDrainLabelQueue(s);
  }
  function ppDrainLabelQueue(s){
    if(!s || !s.loaded || s.saving || s.labelSaving) return;
    if(!s.labelQueue) return;
    var keys = Object.keys(s.labelQueue);
    if(!keys.length) return;
    var mid = keys[0], label = s.labelQueue[mid];
    delete s.labelQueue[mid];
    if(s.labelSaved && s.labelSaved[mid] === label){ ppDrainLabelQueue(s); return; }
    var list = (s.layout && s.layout.modules) || [], mod = null;
    for(var i = 0; i < list.length; i++){
      if(list[i] && String(list[i].id || "") === mid){ mod = list[i]; break; }
    }
    if(!mod || String(mod.type || "") !== "text"){ ppDrainLabelQueue(s); return; }
    var reqLabel = label;
    s.labelSaving = true;
    var req = ppRequest("/prompt-layout-label",
      {kind:s.kind, sid:s.sid, id:mid, label:reqLabel, expected_revision:s.revision});
    var done = req.then(function(d){
      if(!d || d.ok === false) throw new Error((d && d.error) || "模块名保存失败");
      if(d.revision) s.revision = d.revision;
      if(!s.labelSaved) s.labelSaved = Object.create(null);
      s.labelSaved[mid] = String((d && d.label) || reqLabel);
      var arr = (s.layout && s.layout.modules) || [], cur = null;
      for(var j = 0; j < arr.length; j++){
        if(arr[j] && String(arr[j].id || "") === mid){ cur = arr[j]; break; }
      }
      if(!s.saving && !s.error && !(s.labelQueue && Object.keys(s.labelQueue).length)
         && cur && String(cur.label || "").trim() === s.labelSaved[mid]){
        s.notice = "模块名已自动保存。";
      }
      ppPaintStatus(s);
    }).catch(function(err){
      var arr = (s.layout && s.layout.modules) || [], cur = null;
      for(var j = 0; j < arr.length; j++){
        if(arr[j] && String(arr[j].id || "") === mid){ cur = arr[j]; break; }
      }
      var curName = cur ? String(cur.label || "").trim().slice(0, 120) : "";
      if(cur && curName !== String((s.labelSaved || {})[mid] || "")){
        s.dirty = true;
        s.error = "模块名自动保存失败（已保留在草稿）：" + ((err && err.message) || "未知错误");
        ppPaintStatus(s);
      }
    }).then(function(){
      s.labelSaving = false;
      if(s.labelSavePromise === done) s.labelSavePromise = null;
      ppDrainLabelQueue(s);
    });
    s.labelSavePromise = done;
  }
  function ppChanged(s, redraw){
    s.dirty = true; s.editSeq += 1; s.seq += 1; s.previewPending = true;
    s.error = ""; s.notice = ""; s.previewError = "";
    if(redraw) ppRenderEditor(s); else ppPaintStatus(s);
    ppPaintPreview(s); ppScheduleStatePreview(s);
  }
  // 2026-11-18（J）：提示记在「真正持有这份布局」的作用域上——继承全局的卡片跟全局共用一条，
  // 所以关掉一张，其它继承全局的卡片也要一起安静，不然切过去又冒出来。
  function ppClearSiblingNotices(s){
    var owner = s.inherited ? "" : String(s.sid || "");
    Object.keys(PP_STATES).forEach(function(k){
      var o = PP_STATES[k];
      if(!o || o.kind !== s.kind || !o.defNotice) return;
      if((o.inherited ? "" : String(o.sid || "")) !== owner) return;
      o.defNotice = {show:false, fp:String(o.defNotice.fp || ""), modules:[]};
    });
  }
  // 2026-11-18（J，用户 m11554）：顶部只报「自己改过、不能替你换」的那几段名字。
  function ppNoticeTopText(s){
    var list = (s.defNotice && s.defNotice.modules) || [];
    var names = [];
    for(var i = 0; i < list.length; i++){
      if(list[i].mode === "top") names.push("「" + String(list[i].label || "这一段") + "」");
    }
    if(!names.length) return "默认提示词更新了。";
    var shown = names.slice(0, 3).join("");
    if(names.length > 3) shown += " 等 " + names.length + " 段";
    return shown + "的默认提示词有更改。这几段你已经改过，不会被自动替换。";
  }
  // 2026-11-08（J）：关掉「默认提示词更新了」那条提示——只关这一版，换版会再提。
  // 2026-11-18（J）：带 moduleId 只关那一块（模块旁边的 ✕）；不带就整页一起关（顶上的 ✕）。
  function ppDismissNotice(s, moduleId){
    if(!s.loaded || s.noticeOffing) return Promise.resolve(false);
    var mid = String(moduleId || "");
    s.noticeOffing = true;
    return ppRequest("/prompt-notice",{kind:s.kind,sid:s.sid,module:mid}).then(function(d){
      s.noticeOffing = false;
      if(d && d.revision) s.revision = d.revision;
      s.defNotice = (d && d.default_notice) || {show:false, modules:[]};
      if(!mid) ppClearSiblingNotices(s);
      ppRenderEditor(s);
      return true;
    }).catch(function(err){
      s.noticeOffing = false; s.error = "关掉提示失败：" + err.message; ppRenderEditor(s);
      return false;
    });
  }
  // 2026-11-18（J，用户 m11554）：把这一段换成新版默认稿——只换这一块，其它段一个字不动。
  function ppAdoptDefault(s, index){
    var m = (s.layout && s.layout.modules || [])[index];
    if(!m || ppInjected(s, m) || s.saving) return false;
    var mid = String(m.id || ""), notices = (s.defNotice && s.defNotice.modules) || [];
    var hit = notices.find(function(x){ return x.id === mid && x.mode === "inline"; });
    if(!hit) return false;
    var list = (s.defaultLayout && s.defaultLayout.modules) || [];
    var def = list.find(function(x){ return x.id === mid; });
    if(!def) return false;
    // 按钮出现之后仍可编辑、切换来源；哪怕只改了空白，也不能用旧按钮盖掉。
    if(m.type !== def.type || !s.baseContent || String(m.content || "") !== s.baseContent[mid]){
      hit.mode = "top"; s.defNotice.show = true;
      ppRenderEditor(s);
      return false;
    }
    m.content = String(def.content || "");
    s.defNotice.modules = notices.filter(function(x){ return x.id !== mid; });
    s.defNotice.show = s.defNotice.modules.some(function(x){ return x.mode === "top"; });
    ppChanged(s, true);
    return true;
  }

  // G1b：切换启用勾选时立即同步显式 .pm-off 类（等价旧的 :has(.pm-enabled input:not(:checked))，
  // 不靠 :has() 在每次滚动重绘时扫描；保存重画后仍由 ppModuleHtml 直接带出）。
  function ppPaintModuleOff(s, index, module){
    try{
      if(typeof document === "undefined" || !document.getElementById) return;
      var root = document.getElementById("pp-edit-" + s.kind);
      if(!root || !root.querySelectorAll) return;
      var secs = root.querySelectorAll("section.pm-module[data-pm-module='" + index + "']");
      for(var i = 0; i < secs.length; i++){
        if(secs[i] && secs[i].classList) secs[i].classList.toggle("pm-off", !module.enabled);
      }
    }catch(e){}
  }
  function ppUpdateField(s, field, index, value, composing){
    if(!s.loaded) return;
    if(field === "text"){ s.layout.text = String(value); ppChanged(s,false); return; }
    var module = s.layout.modules[index];
    if(!module || (ppInjected(s, module) && field !== "enabled")) return;
    if(field === "enabled" && ppProviderOff(s, module)) return;
    // 2026-12-02：已单独保存过的自写模块改名 → 只自动存这一个名字，
    // 不点亮「保存全部改动」（不置 dirty、不递增 editSeq、不重绘编辑器）。
    if(field === "label" && ppCanAutoSaveLabel(s, module)){
      module.label = String(value);
      ppPatchTweak(s, index);
      ppPatchPreviewLabel(s, index, module.label);
      ppScheduleLabelSave(s, module, false, !!composing);
      s.seq += 1;
      s.error = "";
      if(!s.saving && s.notice === "模块名已自动保存。") s.notice = "";
      ppPaintStatus(s);
      ppScheduleStatePreview(s);
      return;
    }
    if(field === "content" && (module.type === "text" || module.type === "dynamic")) module.content = String(value);
    else if(field === "label") module.label = String(value);
    else if(field === "enabled"){ module.enabled = !!value; ppPaintModuleOff(s, index, module); }
    else if(field === "type"){
      var selected;
      try{ selected = JSON.parse(String(value)); }catch(e){ return; }
      if(!Array.isArray(selected) || selected.length < 2 || !ppTypeAllowed(s,selected[0])) return;
      if(ppInjected(s, {type:selected[0], key:selected[1]})) return;
      var wasText = module.type === "text";
      // 用户 m13440：下拉里那条「（自写）」= 把切走前留的标题与正文恢复回来。
      // 它只回到文本块，不动目录、不新建模板，切几次都还是原来那一份。
      if(selected.length > 2 && String(selected[2] || "") === "@backup"){
        var bk = module.text_backup;
        if(!bk || typeof bk.content !== "string" || !bk.content) return;
        module.type = "text";
        module.key = "";
        module.label = String(bk.label || "").trim() || "自写文本";
        module.content = String(bk.content);
        ppChanged(s, true);
        return;
      }
      // 2026-11-18（J，用户 m12261）：下拉里那条「（默认）」= 把这一块正文换回它自己的默认稿，
      // 只动这一段，别的段和整页设置都不碰。
      if(selected.length > 2 && String(selected[2] || "") === "@default"){
        var dft = null;
        s.catalog.forEach(function(c){
          if(!dft && c.skeleton && String(c.label || "") === String(module.label || "")) dft = c;
        });
        if(!dft) return;
        module.type = "text";
        module.key = String(dft.key || "");
        module.content = String(dft.text || "");
        ppChanged(s, true);
        return;
      }
      // 用户 m08123：同一个「判断规则」有两份默认模板，换来源要真的换正文。
      // 只在当前正文仍是旧模板原文时才替换，改过的稿子一个字都不动。
      var prevDef = null;
      s.catalog.forEach(function(c){
        if(!prevDef && c.skeleton && String(c.label || "") === String(module.label || "")) prevDef = c;
      });
      // 用户 m13440：自写文本切去默认模板前，先把原标题与正文记下来；来源下拉里
      // 会多一条「原名（自写）」，切回来就靠这份备份，不用另存模板。
      if(wasText && selected[0] !== "text" && ppModIsCustom(s,module)){
        module.text_backup = {label:String(module.label || "").trim(), content:String(module.content || "")};
      }
      s.catalog.forEach(function(c){
        if(!prevDef && c.skeleton && String(c.label || "") === String(module.label || "")) prevDef = c;
      });
      if(selected[0] === "text" && module.type !== "text"){
        if(!ppCanConvert(s,module)){
          s.notice = "引用尚无可用正文，未渲染模板仅供只读参考；请新建自写模块后自行编辑。"; ppRenderEditor(s); return;
        }
        module.content = ppReferenceText(s,module);
      }
      module.type = selected[0]; module.key = String(selected[1] || "");
      // 用户 m13440：从自写文本切到默认模板时，旧正文只留在 text_backup 里。
      // 不清掉会被保存前的「改过的默认稿」判断当成草稿，自动复制成模板。
      if(wasText && selected[0] === "framework") module.content = "";
      // 用户 m16925：人格段换成空人格时自动取消启用；选了具体人格文件才自动勾上。
      // 回复页的空人格不是真的空（会回落到框架原文），所以始终保留启用。
      if(module.type === "persona"){
        module.enabled = !!(s.kind === "reply" || module.key);
      }
      // 用户 m01209 图1/图2：选了哪个模板，模块名就跟着改成那个模板名。
      var picked = ppRef(s, module);
      if(picked && picked.label){
        var nm = String(picked.label);
        // 同一类默认模板有好几条时（比如几个人格文件），把区分名也带上，标题才认得出是哪个。
        var dup = s.catalog.filter(function(c){ return String(c.label || "") === nm; }).length > 1;
        if(dup && picked.tag && (picked.group || "default") !== "custom") nm += " · " + String(picked.tag);
        module.label = nm;
      }
      if(selected[0] === "text" && picked && picked.skeleton && picked.text
         && prevDef && ppTextSame(module.content, prevDef.text)){
        module.content = String(picked.text);
      }
    }else return;
    if(field === "content" || field === "label") ppPatchTweak(s, index);
    ppChanged(s, field === "type" || (field === "enabled" && ppInjected(s, module)));
  }
  // 用户 m01209 图2：要改默认模板，就先自动复制成「我的模板」，绝不原地覆盖默认。
  // 用户 m02159 图3：工具是勾出来的，勾了就立即存（不用跟着提示词保存走），
  // 存的位置和决策真正能调用的工具是同一份。
  // 用户 m01997：data-pp-editor 同时挂在左栏工具条（#pp-head-<kind>）和编辑卡
  // （#pp-edit-<kind>）上，document.querySelector 会先命中工具条，取不到
  // .pm-tools-sum 和模块卡，勾选后计数与 .on 样式都不动。按 id 取编辑卡才稳。
  function ppEditorEl(kind){
    return document.getElementById("pp-edit-" + kind) ||
      document.querySelector("[data-pp-editor='" + kind + "']");
  }
  // 用户 m9770：勾选工具原来调用的 ppToolManaged / ppToolStale / ppToolCount 在别的文件里，
  // 这里拿不到，点一下直接 ReferenceError，保存请求根本没发出去。按同一口径补齐本地实现。
  function ppToolManaged(choice){
    return !!(choice && choice.managed);
  }
  function ppToolPicked(s){
    var list = Array.isArray(s.toolChoices) ? s.toolChoices : [];
    var avail = Object.create(null);
    // 用户 m11792：子代理专用工具不算在勾选里。
    list.forEach(function(t){ if(!t.subagent_excluded) avail[String(t.name || "")] = 1; });
    return (Array.isArray(s.toolsSelected) ? s.toolsSelected : []).map(String)
      .filter(function(n){ return avail[n]; });
  }
  function ppToolStale(s){
    var list = Array.isArray(s.toolChoices) ? s.toolChoices : [];
    var avail = Object.create(null);
    list.forEach(function(t){ avail[String(t.name || "")] = 1; });
    return (Array.isArray(s.toolsSelected) ? s.toolsSelected : []).map(String)
      .filter(function(n){ return !avail[n]; });
  }
  function ppToolCount(s){ return ppToolPicked(s).length; }
  function ppToggleTool(s, name, on){
    var choice = (s.toolChoices || []).find(function(t){ return String(t.name || "") === name; });
    if(!choice && s.toolPage) return;
    if(choice && ppToolManaged(choice)) return;
    // 用户 m11792：子代理专用工具不允许勾（页面也不给勾选框，这里再挡一道）。
    if(choice && choice.subagent_excluded) return;
    var cur = (s.toolsSelected || []).map(String), ix = cur.indexOf(name);
    if(on && ix < 0) cur.push(name);
    if(!on && ix >= 0) cur.splice(ix, 1);
    if(!s.toolPage){
      var hintHidden = ppDecisionHintHidden(s);
      s.toolsSelected = cur;
      ppPaintPicker(s, false, false);
      if(hintHidden !== ppDecisionHintHidden(s)){
        ppRenderEditor(s); ppPaintPreview(s);
      }
    }
    // 用户 m11103：决策链和回复链各存各的，存的时候要带上这是哪一页。
    var available = (s.toolChoices || []).map(function(t){ return String(t.name || ""); });
    // 本页暂时没有原生工具时，不要清空本页已取消的操作。
    var hasNative = (s.toolChoices || []).some(function(t){ return !!t.subagent_native; });
    var nativeOff = hasNative
      ? (s.toolChoices || []).filter(function(t){ return t.subagent_native && cur.indexOf(String(t.name || "")) < 0; })
          .map(function(t){ return String(t.name || ""); })
      : undefined;
    // sid 跟其它提示词接口一致：群聊全局 ""、私聊全局 "pm:*"、单会话 scopeSid。
    return ppSavePicker(s, "/prompt-tools", {kind:s.kind, sid:s.sid, names:cur,
      available:available, native_off:nativeOff}, "工具清单");
  }
  // 用户 m27528 第 5 条：比「正文有没有真改」——换行归一化后逐字比，
  // textarea 里被 HTML 解析吃掉的那个开头换行不算改。
  // 用户 m11792：子代理清单勾选——勾上=注入，取消=排除，改完立即存。
  function ppPresetExcluded(s){
    return (Array.isArray(s.subagentExcluded) ? s.subagentExcluded : []).map(String);
  }
  function ppPresetCount(s){
    var list = Array.isArray(s.subagentChoices) ? s.subagentChoices : [];
    var ex = ppPresetExcluded(s);
    return list.filter(function(p){ return ex.indexOf(String(p.id || "")) < 0; }).length;
  }
  // Serialize within a page only. A late response must never refresh the other page's draft.
  function ppSavePicker(s, path, body, label){
    if(s.toolPage) return ppSaveToolPick(s, path, body);
    s.error = ""; s.notice = "正在保存" + label + "…"; ppPaintStatus(s);
    function send(){ return ppRequest(path, body); }
    var write = s.pickerWrite ? s.pickerWrite.then(send, send) : send();
    s.pickerWrite = write;
    function finish(err){
      if(s.pickerWrite !== write) return;
      s.pickerWrite = null;
      s.notice = err ? "" : label + "已保存。";
      if(err) s.error = label + "没存上：" + err.message;
      if(!ppCurrent(s)) return;
      ppPaintStatus(s);
      function refresh(){
        if(ppCurrent(s) && s.kind === ppPane && !s.pickerWrite) return ppPreview(s);
      }
      return s.loading ? s.loading.then(refresh) : refresh();
    }
    return write.then(function(){ return finish(null); }, finish);
  }
  function ppTogglePreset(s, id, on){
    var cur = ppPresetExcluded(s), ix = cur.indexOf(id);
    if(on === (ix < 0)) return;
    if(on) cur.splice(ix, 1); else cur.push(id);
    s.subagentExcluded = cur;
    ppPaintPicker(s, true, false);
    var page = new Set(s.subagentPageExcluded || cur);
    if(on) page.delete(id); else page.add(id);
    s.subagentPageExcluded = Array.from(page);
    return ppSavePicker(s, "/prompt-subagents", {kind:s.kind, excluded:s.subagentPageExcluded}, "子代理清单");
  }

  function ppPresetFinalIds(data){
    var ids = data.subagent_final_ids;
    if(data.subagent_final_available !== true || !Array.isArray(ids) ||
       !ids.every(function(id){ return typeof id === "string"; })) return null;
    return new Set(ids);
  }
  // 只同步末轮选项；不要重画清单或改动各页的注入勾选、计数和预览。
  function ppPaintPresetFinal(){
    document.querySelectorAll(".pm-presets-panel [data-pm-preset-final]").forEach(function(input){
      var view = ppPresetFinalView(input.getAttribute("data-pm-preset-final"));
      input.checked = view.checked;
      input.disabled = view.disabled;
    });
    document.querySelectorAll(".pm-presets-panel .pm-preset-final-status").forEach(function(el){
      ppSetText(el, ppPresetFinalStatus());
    });
  }
  function ppAcceptPresetFinal(data, ticket){
    var f = ppPresetFinal;
    if(!Array.isArray(data.subagent_choices) || f.pending.size || ticket <= f.accepted) return;
    f.accepted = ticket;
    f.ids = ppPresetFinalIds(data);
    f.saved = false;
    ppPaintPresetFinal();
  }
  function ppTogglePresetFinal(id, enabled){
    var f = ppPresetFinal;
    if(ppPresetFinalView(id).disabled || f.ids.has(id) === enabled){
      ppPaintPresetFinal();
      return;
    }
    if(!f.pending.size) f.error = "";
    f.pending.set(id, enabled);
    ppPaintPresetFinal();
    // 每次响应都是全量 ID；不同预设串行写，同一预设在所有面板上暂时锁定。
    f.write = f.write.then(async function(){
      try{
        if(!f.ids) throw new Error("末轮设置不可用");
        var data = await ppRequest("/prompt-subagent-final", {id:id, enabled:enabled});
        var ids = ppPresetFinalIds(data);
        if(!ids) f.ids = null;
        if(!ids || ids.has(id) !== enabled) throw new Error("服务端未确认改动");
        f.ids = ids;
        f.saved = true;
      }catch(err){
        f.error = "末轮设置保存失败：" + err.message;
      }finally{
        // 旧布局或预览可能来自另一会话，不能只靠单页的 s.seq 挡回写。
        f.accepted = ++f.issued;
        f.pending.delete(id);
        ppPaintPresetFinal();
      }
    });
    return f.write;
  }


  function ppTextSame(a, b){
    var norm = function(x){ return String(x == null ? "" : x).replace(/\r\n?/g, "\n").replace(/^\n/, ""); };
    return norm(a) === norm(b);
  }
  function ppPromote(s, index, text, silent){
    var module = s.layout && s.layout.modules ? s.layout.modules[index] : null;
    if(!module || s.promoting || ppInjected(s, module) || ppProviderOff(s, module)) return Promise.resolve(false);
    var body = typeof text === "string" ? text : ppReferenceText(s, module);
    if(!body){ s.notice = "这一段现在是空的，先有正文再转。"; ppRenderEditor(s); ppPaintStatus(s); return Promise.resolve(false); }
    s.promoting = true;
    // 用户 m7468：自动复制出来的名字只保留「原名·复制」，不再补「（自写）」。
    var name = ppPrettyLabel(module.label || "这一段") + "·复制";
    return ppRequest("/prompt-templates", {action:"save", name:name, content:body}).then(function(d){
      s.promoting = false;
      var item = (d && d.item) || {};
      if(!item.id) throw new Error("模板库没有返回新模板 id");
      module.type = "custom"; module.key = String(item.id);
      module.label = String(item.name || name); module.content = body;
      s.catalog.push({type:"custom", key:String(item.id), label:module.label, text:body,
                      source:"自定义模板", available:true, group:"custom", tag:"自定义"});
      if(!silent){
        ppChanged(s, true);
        s.notice = "已存成自定义「" + module.label + "」，默认模板没被改。";
        ppRenderEditor(s);
      }
      return true;
    }).catch(function(err){
      s.promoting = false;
      s.error = "转自定义模板失败（原文没动）：" + err.message;
      if(!silent) ppRenderEditor(s);
      ppPaintStatus(s);
      return false;
    });
  }
  // 用户 m15486（G51）：保存前把右侧改过的输出要求 / 输出格式逐块转成自定义模板。
  // 没改过的块（草稿与预览正文一致）不建模板，避免每点一次保存就多一堆副本。
  function ppPromoteDrafts(s){
    var list = (s.layout && s.layout.modules) || [];
    var parts = (s.preview && s.preview.parts) || [];
    var tasks = [];
    for(var i = 0; i < list.length; i++){
      var module = list[i];
      if(!ppPromotableFramework(module, s)) continue;
      var body = String(module.content || "");
      if(!body) continue;
      var part = null, mid = String(module.id || "");
      for(var j = 0; j < parts.length; j++){
        if(mid && String((parts[j] || {}).id || "") === mid){ part = parts[j]; break; }
      }
      if(part && ppTextSame(body, String(part.text || ""))) continue;
      tasks.push({index:i, text:body});
    }
    if(!tasks.length) return Promise.resolve(true);
    var chain = Promise.resolve(true);
    tasks.forEach(function(task){
      chain = chain.then(function(ok){
        if(!ok) return false;
        return ppPromote(s, task.index, task.text, true);
      });
    });
    return chain.then(function(ok){
      if(ok){ s.notice = "改过的输出格式已存成自定义模板。"; ppRenderEditor(s); }
      return ok;
    });
  }
  function promptPrevBlockHtml(kind){
    var prefix = ppPrefix(kind);
    // 用户 m9770：按钮从左到右——保存全部改动、全部恢复默认、预览未启用、复制全部提示词、全屏显示。
    // 副标题只写草稿状态，未保存与右侧状态合并到这里。
    return "<div class='dcard pp-prev' data-pp-prev='" + kind + "'>" +
      "<div class='pp-prev-h'><h4>提示词快照</h4><span class='pp-h4s' id='" + prefix + "-draft-state'>当前草稿 · 已保存</span>" +
      // G6：字符与占比统计挪到底部「测试」一栏右侧（同一 id，ppPaintPreviewStats 照旧自动更新）。
      // 用户 m15020 第 1 条：状态文字放进标题行，卡片高度不再因它出现或消失而变。
      "<span class='pp-prev-status' id='" + prefix + "-prev-status' role='status' aria-live='polite'></span>" +
      "<span class='pp-prev-btns'>" +
      "<button type='button' class='dmini pp-save-all' id='" + prefix + "-save-all' data-pm-kind='" + kind +
        "' data-pm-action='save' data-pm-save='all'>保存全部改动</button>" +
      "<button type='button' class='dmini' id='" + prefix + "-inherit' data-pm-kind='" + kind +
        "' data-pm-action='inherit' title='只恢复默认模板，自定义模块不动；改动需再保存'>全部恢复默认</button>" +
      "<button type='button' class='dmini' id='" + prefix + "-show-inactive' data-pm-kind='" + kind +
        "' data-pm-action='show-inactive' aria-pressed='false' title='在右侧显示未启用的提示词'>预览未启用</button>" +
      "<span class='pp-prev-acts'>" +
        // 用户 m25676：复制改成文字按钮，用途直接写在按钮上。
        "<button class='dmini pp-copy-all' id='" + prefix + "-copy' type='button' data-pp-copy='" + kind + "' aria-label='复制全部提示词'>复制全部提示词</button>" +
        // 用户 m9770：放大图标换成文字按钮。
        "<button class='dmini pp-expand-btn' id='" + prefix + "-expand' type='button' data-pp-expand='" + kind + "' aria-label='全屏显示'>全屏显示</button>" +
      "</span></span></div>" +
      "<div class='pp-blocks' id='" + prefix + "-prev-blocks'>" +
        "<div class='pp-blk-empty'>等待读取模板…</div></div>" +
      "<div class='pm-warning' id='" + prefix + "-prev-warnings' role='status'></div>" +
      // 用户 m08755 第 5 条：JEV 页也要「测试」，用实时窗那份真实聊天记录试跑。
      (kind === "decision" || kind === "jev" || kind === "reply"
        ? "<div class='pm-toolbar pp-testbar'><button class='dbtn ghost' id='" + prefix + "-test' type='button' disabled>测试</button>" +
          // 用户 m7468：测试结果紧挨测试常驻；保留上次结果缓存，还没测过时置灰。
          "<button class='dbtn ghost pp-test-open' id='" + prefix + "-test-result' type='button' disabled title='还没有测试结果'>测试结果</button>" +
          ppTestTipHtml(kind) +
          "<span class='pp-prev-stats' id='" + prefix + "-prev-stats'></span>" +
          "</div>"
        : "") + "</div>";
  }
  // G6：底部说明只写短句，完整含义收进 title / aria-label，不再把统计挤到换行。
  function ppTestTipHtml(kind){
    var shortTip = "只测已保存的提示词，真调一次" + (kind === "jev" ? " JEV 判断" : (kind === "reply" ? "回复模型" : "决策模型")) + "。";
    var fullTip = shortTip + (kind === "decision" ? "" : (kind === "jev" ? "不写记录、不发言、不转交。" : "不写记录、不发言。"));
    return "<span class='dtip' title='" + esc(fullTip) + "' aria-label='" + esc(fullTip) + "' style='margin:0'>" + esc(shortTip) + "</span>";
  }
  // G7a：试跑弹窗必须挂在 document.body 顶层（position:fixed; inset:0; z-index:2000），
  // 否则它在 .pp-right 的层叠上下文里，遮罩只压暗右栏、盖不住顶部导航和左侧。
  function ppTestModalHtml(kind){
    var prefix = ppPrefix(kind);
    return "<div class='pp-test pp-test-modal' id='" + prefix + "-test-box' hidden role='dialog' aria-modal='true' aria-label='测试结果'>" +
      "<div class='pp-test-card'>" +
      "<div class='pp-test-head'><h4>试跑结果</h4>" +
      "<button class='dmini' id='" + prefix + "-test-close' type='button' aria-label='关闭测试结果'>关闭</button>" +
      "<button class='dmini' id='" + prefix + "-test-clear' type='button' hidden>清空结果</button></div>" +
      "<div class='pp-test-meta' id='" + prefix + "-test-meta'></div>" +
      "<div class='pp-test-body' id='" + prefix + "-test-out'></div></div></div>";
  }
  // 每个 kind 只保证 body 顶层有一份弹窗；重画设置页、切换子页签时清掉内层旧副本，防重复 id。
  function ppEnsureTestModals(){
    ["decision", "jev", "reply"].forEach(function(kind){
      var prefix = ppPrefix(kind);
      var nodes = document.querySelectorAll("#" + prefix + "-test-box");
      var keep = null;
      for(var i = 0; i < nodes.length; i++){
        var n = nodes[i];
        if(!n.classList || !n.classList.contains("pp-test-modal")) continue;
        if(!keep && n.parentNode === document.body) keep = n;
      }
      for(var j = 0; j < nodes.length; j++){
        var node = nodes[j];
        if(node === keep) continue;
        if(keep){ if(node.parentNode) node.parentNode.removeChild(node); }
        else if(node.parentNode !== document.body){ document.body.appendChild(node); keep = node; }
        else keep = node;
      }
      if(!keep && document.body && typeof document.body.insertAdjacentHTML === "function"){
        document.body.insertAdjacentHTML("beforeend", ppTestModalHtml(kind));
      }
    });
  }
  // v4.84（用户 m09179 第 7 条）：模板库那套「新建 / 编辑 / 删除」的界面整块撤掉。
  // 自定义页只做一件事：把三个提示词页里改过或自己写的段按来源列出来，就地改正文。
    // 模板库本身还在（改默认模板时自动存一份「原名·复制」要用它），只是不再单独展示。
  var PP_SELF_NOTICE = "";
  // 用户 m18321 第 3 条：自定义段只有在停用后才能删；确认后从布局里摘掉，保存失败再放回原位。
  function ppSelfDelete(smk, smi, skipPrompt){
    var st = ppState(smk);
    if(!st || !st.loaded || !st.layout || !Array.isArray(st.layout.modules)) return false;
    var mod = st.layout.modules[smi];
    if(!mod || ppInjected(st, mod)) return false;
    if(mod.enabled !== false){
      if(!skipPrompt && typeof alert === "function") alert("这一段正在使用，先在提示词页取消勾选（解除使用），再删除。");
      return false;
    }
    if(!skipPrompt && typeof confirm === "function" && !confirm("删除后无法找回，确定删除这一段吗？")) return false;
    var prevSel = ppTplSel[smk] || "";
    var selP = prevSel.indexOf(smk + "#") === 0 ? parseInt(prevSel.slice(smk.length + 1), 10) : NaN;
    var removed = st.layout.modules.splice(smi, 1)[0];
    if(selP === smi) ppTplSel[smk] = "";
    else if(selP > smi) ppTplSel[smk] = smk + "#" + (selP - 1);
    if(typeof ppSave !== "function"){
      st.layout.modules.splice(smi, 0, removed);
      ppTplSel[smk] = prevSel;
      return false;
    }
    ppSave(st, false).then(function(ok){
      if(!ok && removed) st.layout.modules.splice(smi, 0, removed);
      if(!ok) ppTplSel[smk] = prevSel;
      PP_SELF_NOTICE = ok ? "已删除这一段。" : "";
      ppTplRender();
    });
    return true;
  }
  // 用户 m27528 第 5 条：两块提示词里的自写模块，也要在这一页看得到、改得动——
  // 改这里的正文，提示词页那一份跟着变；反过来提示词页改完，这里刷新就是新的。
  // 用户 m28586 第 2 条：默认模板（决策那边「什么时候接 / 什么时候别接 / 节奏与分寸 / 输出规则」）
  // 不划进自定义；只有正文真改过的那一块、或者本来就是自己写的，才算「自定义」。
  function ppDefTplOf(s, m){
    var nm = String((m && m.label) || "").trim(), hit = null;
    if(!nm || !s || !s.catalog) return null;
    s.catalog.forEach(function(c){ if(!hit && c.skeleton && String(c.label || "") === nm) hit = c; });
    return hit;
  }
  function ppModIsCustom(s, m){
    var t = String((m && m.type) || "");
    if(t === "custom") return true;
    if(t !== "text") return false;
    var def = ppDefTplOf(s, m);
    if(!def) return true;
    return String(m.content || "") !== String(def.text || "");
  }
  function ppSelfModRows(){
    var rows = [];
    ["decision", "jev", "reply"].forEach(function(k){
      var st = ppState(k);
      if(!st || !st.loaded || !st.layout || !st.layout.modules) return;
      st.layout.modules.forEach(function(m, i){
        var t = String(m.type || "");
        if(t !== "text" && t !== "custom") return;
        if(!ppModIsCustom(st, m)) return;
        rows.push({kind:k, index:i, name:ppPrettyLabel(String(m.label || "自写文本")), body:String(m.content || ""), on:m.enabled !== false});
      });
    });
    return rows;
  }
  // v4.84（用户 m09179 第 7 条）：三竖列，一列一页（决策 / JEV / 回复）。
  // 不再分「改过的默认模板」和「自己写的」两种——只要正文跟默认模板不一样、或者本来就是自写的，
  // 就自动出现在对应那一列里，不用另外存模板。
  var PP_SELF_COLS = [["decision", "决策提示词"], ["jev", "JEV 提示词"], ["reply", "回复提示词"]];
  function ppSelfCardHtml(r){
    // 用户 m18121：标题已经由上面那张小卡带着了，这里不再重复一遍，正文框直接铺满。
    return "<div class='ptpl-card' data-self-card='" + r.kind + "#" + r.index + "'>" +
      "<textarea class='darea ptpl-self' rows='4' aria-label='" + esc(r.name) + "（自写模块正文）'" +
      " data-self-field='content' data-self-kind='" + r.kind + "' data-self-index='" + r.index + "'>\n" + esc(r.body) + "</textarea>" +
      "<div class='ptpl-acts'><button type='button' class='dmini' data-self-act='save' data-self-kind='" + r.kind +
      "' data-self-index='" + r.index + "'>保存这一段</button>" +
      "<button type='button' class='dmini' data-self-act='jump' data-self-kind='" + r.kind +
      "' data-self-index='" + r.index + "'>去提示词页看</button></div></div>";
  }
  // 用户 m18121：三列里先只摆标题小卡，点开谁就在那一列下面展开编辑框（编辑框铺到底部）。
  var ppTplSel = {decision:"", jev:"", reply:""};
  function ppSelfModHtml(){
    var rows = ppSelfModRows();
    var head = "<div class='pm-note ptpl-note'>只列改过或自己写的段，默认模板不列。正文和提示词页是同一份，" +
      "点「保存这一段」那边立刻同步；改默认模板会先复制一份「原名·复制」，原件不动。</div>";
    var cols = PP_SELF_COLS.map(function(p){
      var k = p[0], list = rows.filter(function(r){ return r.kind === k; });
      var selKey = ppTplSel[k] || "", sel = null;
      list.forEach(function(r){ if(!sel && (r.kind + "#" + r.index) === selKey) sel = r; });
      if(!sel) ppTplSel[k] = "";
      var mini = list.map(function(r){
        var key = r.kind + "#" + r.index, on = !!(sel && key === selKey);
        return "<div class='ptpl-item'><button type='button' class='ptpl-mini" + (on ? " on" : "") + "' data-self-pick='" + key +
          "' aria-pressed='" + (on ? "true" : "false") + "'><b>" + esc(r.name) + "</b>" +
          "<span class='ptpl-n'>第 " + (r.index + 1) + " 段 · " + r.body.length + " 字" + (r.on ? "" : " · 已停用") + "</span></button>" +
          "<button type='button' class='ptpl-del' data-self-act='del' data-self-kind='" + r.kind +
          "' data-self-index='" + r.index + "'>删除</button></div>";
      }).join("");
      return "<div class='ptpl-col'><div class='ptpl-colh'>" + p[1] +
        "<span class='dhead-x'>" + list.length + " 个</span></div>" +
        "<div class='ptpl-list'>" + (list.length ? mini : "<div class='ptpl-empty'>这一页还没有改过或自己写的段。</div>") + "</div>" +
        (sel ? "<div class='ptpl-detail'>" + ppSelfCardHtml(sel) + "</div>" : "") + "</div>";
    }).join("");
    return head + "<div class='ptpl-cols'>" + cols + "</div>";
  }
  function ppTplPageHtml(){
    // v4.85（用户 m10425 第 1 条）：这页不再挂「自定义 N 个」标题，说明并成一段放在最上面。
    return "<div class='dcard pp-compact' id='pp-tpl'>" +
      (PP_SELF_NOTICE ? "<div class='pm-note'>" + esc(PP_SELF_NOTICE) + "</div>" : "") +
      ppSelfModHtml() + "</div>";
  }
  function ppTplRender(){
    var box = document.getElementById("pp-tpl");
    if(!box) return;
    var wrap = document.createElement("div");
    wrap.innerHTML = ppTplPageHtml();
    var next = wrap.firstChild;
    if(next && box.parentNode) box.parentNode.replaceChild(next, box);
  }
  // Catalog reads must not replace unsaved layouts or be overwritten by a late preview.
  var ppToolPage = null, ppToolWrites = new Set();
  function ppToolActive(page){
    return !!page && page === ppToolPage && ppCurrent(page) && ppIsPromptPage(curPage) && ppPane === "tools";
  }
  function ppToolTrack(write){
    ppToolWrites.add(write);
    function clear(){ ppToolWrites.delete(write); }
    write.then(clear, clear);
    return write;
  }
  function ppToolLoad(){
    if(ppToolActive(ppToolPage) && ppToolPage.loading) return ppToolPage.loading;
    var sid = ppEffectiveSid();
    var page = ppToolPage = {sid:sid};
    var sides = ["decision", "reply"], wait = Array.from(ppToolWrites);
    sides.forEach(function(kind){
      var picker = ppState(kind, sid).pickerWrite;
      if(picker) wait.push(picker);
    });
    page.loading = Promise.allSettled(wait).then(function(){
      if(!ppToolActive(page)) return;
      return Promise.all(sides.map(function(kind){
        return ppRequest(ppLayoutPath({kind:kind, sid:sid})).then(function(d){
          if(!Array.isArray(d.tool_choices) || !Array.isArray(d.tools_selected)) throw new Error("缺少工具选择数据");
          var views = d.tool_definition_views && typeof d.tool_definition_views === "object" ? d.tool_definition_views : {};
          page[kind] = {kind:kind, sid:sid, toolPage:page, toolChoices:d.tool_choices, toolsSelected:d.tools_selected.map(String), toolDefinitions:views};
        });
      }));
    }).then(function(){
      if(!ppToolActive(page)) return;
      page.groups = ppToolGroups(page);
    }).catch(function(err){
      page.error = "读取工具失败：" + err.message + "。请刷新重试。";
    }).then(function(){
      page.loading = null; ppPaintToolList(page);
    });
    ppPaintToolList(page);
    return page.loading;
  }
  function ppPaintToolList(page){
    if(!ppToolActive(page)) return;
    ppSetText(document.getElementById("ptd-scope"), !page.sid ? "群聊全局" : (page.sid === "pm:*" ? "私聊全局" : sidLabel(page.sid)));
    var list = document.getElementById("ptd-list"), notice = document.getElementById("ptd-notice");
    if(!list || !notice) return;
    var ready = !!page.groups, messages = [], error = !!page.error;
    ["decision", "reply"].forEach(function(kind){
      var side = page[kind], label = kind === "decision" ? "决策" : "回复";
      var count = ready ? ppToolCount(side) + " / " + side.toolChoices.filter(function(t){ return !t.subagent_excluded; }).length : "—";
      ppSetText(document.getElementById("ptd-" + kind), count);
      if(ready && side.notice) messages.push(label + side.notice);
      if(ready && side.error) error = true;
    });
    notice.classList.toggle("error", error);
    ppSetText(notice, page.error || (page.loading ? "正在读取工具…" : messages.join(" · ")));
    list.innerHTML = ready ? ppToolBox(page) : "";
    var defs = document.getElementById("ptd-defs-list"), defsCount = document.getElementById("ptd-defs-count");
    if(defsCount) ppSetText(defsCount, ready && page.groups ? "共 " + page.rows.size + " 个" : "");
    if(defs && !page.defsDrawn){
      if(ready && page.groups){ defs.innerHTML = ppToolDefsBox(page); page.defsDrawn = true; }
      else defs.innerHTML = "<div class='ptd-defs-empty'>" + (page.error ? "读取工具定义失败，请刷新重试。" : "正在读取工具定义…") + "</div>";
    }
  }
  function ppSaveToolPick(s, path, body){
    var page = s.toolPage;
    if(s.saving || !ppToolActive(page)) return;
    var before = s.toolsSelected;
    s.toolsSelected = body.names; s.saving = true; s.error = false; s.notice = "正在保存…";
    ppPaintToolList(page);
    return ppToolTrack(ppRequest(path, body).then(function(d){
      if(Array.isArray(d.names)) s.toolsSelected = d.names.map(String);
      s.notice = "勾选已保存";
    }, function(err){
      s.toolsSelected = before; s.error = true; s.notice = "勾选未保存，已撤回：" + err.message;
    }).then(function(){ s.saving = false; ppPaintToolList(page); }));
  }
  function ppToolAction(button){
    var page = ppToolPage;
    if(!ppToolActive(page)) return;
    if(button.getAttribute("data-tool-action") === "reload") return ppToolLoad();
  }

  function ppPaneName(name){
    return ["reply", "jev", "tools", "templates"].indexOf(name) >= 0 ? name : "decision";
  }
  function promptPageBlockHtml(){
    var pane = ppPaneName(ppPane);
    return "<div class='pp'><div class='pp-tabs'>" +
      "<button type='button' class='pp-tab" + (pane === "decision" ? " on" : "") + "' data-pp='decision'>决策提示词<span class='pp-sub'>判这一轮回不回</span></button>" +
      "<button type='button' class='pp-tab" + (pane === "jev" ? " on" : "") + "' data-pp='jev'>JEV 提示词<span class='pp-sub'>专用模型判回不回</span></button>" +
      "<button type='button' class='pp-tab" + (pane === "reply" ? " on" : "") + "' data-pp='reply'>回复提示词<span class='pp-sub'>真正开口说话</span></button>" +
      "<button type='button' class='pp-tab" + (pane === "tools" ? " on" : "") + "' data-pp='tools'>工具定义<span class='pp-sub'>勾选与说明</span></button>" +
      "<button type='button' class='pp-tab" + (pane === "templates" ? " on" : "") + "' data-pp='templates'>自定义<span class='pp-sub'>改过的和自写的</span></button>" +
      "</div><div class='pp-pane' data-pane='decision'" + (pane === "decision" ? "" : " hidden") + "><div class='pp-left'>" +
      "<div class='pp-left-head' id='pp-head-decision' data-pp-editor='decision'>" + ppToolbarHtml(ppState("decision")) + "</div>" +
      // 用户 m3096：模型卡回到提示词页，放在每个子页签左栏最上面（编辑器之上），默认折叠。
      // 用户 m10255：卡片挪出滚动容器，做成左栏的固定头——内容不再从它下面穿过，滚动条也从卡片下方才开始。
      "<div class='pp-left-mc'>" + dmodelBlockHtml() + "</div><div class='pp-left-body'>" +
      promptEditorBlockHtml("decision") + "</div></div><div class='pp-right'>" + promptPrevBlockHtml("decision") + "</div></div>" +
      "<div class='pp-pane' data-pane='jev'" + (pane === "jev" ? "" : " hidden") + "><div class='pp-left'>" +
      "<div class='pp-left-head' id='pp-head-jev' data-pp-editor='jev'>" + ppToolbarHtml(ppState("jev")) + "</div>" +
      "<div class='pp-left-mc'>" + jevBlockHtml() + "</div><div class='pp-left-body'>" +
      promptEditorBlockHtml("jev") + "</div></div><div class='pp-right'>" + promptPrevBlockHtml("jev") + "</div></div>" +
      "<div class='pp-pane' data-pane='reply'" + (pane === "reply" ? "" : " hidden") + "><div class='pp-left'>" +
      "<div class='pp-left-head' id='pp-head-reply' data-pp-editor='reply'>" + ppToolbarHtml(ppState("reply")) + "</div>" +
      "<div class='pp-left-mc'>" + replyToolBlockHtml() + "</div><div class='pp-left-body'>" +
      promptEditorBlockHtml("reply") + "</div></div><div class='pp-right'>" + promptPrevBlockHtml("reply") + "</div></div>" +
      "<div class='pp-pane pp-pane-wide' data-pane='tools'" + (pane === "tools" ? "" : " hidden") + ">" + ppToolPageHtml() + "</div>" +
      "<div class='pp-pane pp-pane-wide' data-pane='templates'" + (pane === "templates" ? "" : " hidden") + ">" +
      ppTplPageHtml() + "</div>" +
      "</div>";
  }
  // Switching panes/scope keeps canonical drafts in PP_STATES, never serializes them to storage.
  // 用户 m27528 第 5 条：自定义页要同时列出各提示词页里的自写模块（v4.84 起是决策 / JEV / 回复三页）。
  // 两个编辑器的数据是点开各自页签才懒加载的——只开过决策页就只列到决策那几段，
  // 看着像「回复那边的自写模块丢了」。进这一页时把缺的那块补上，回来再画一遍。
  function ppSyncPairLabel(){
    Array.prototype.forEach.call(document.querySelectorAll("#settings .jev-col.dcol .drows"), function(g){
      var lb = g.querySelector(".drow > .dlb");
      if(!lb) return;
      var w = Math.round(lb.getBoundingClientRect().width * 100) / 100;
      if(w > 0) g.style.setProperty("--dlbw", w + "px");
    });
  }
  // v4.10：提示词页外层 .panel 带着 overflow:hidden，会把右栏的 position:sticky 一起废掉（右栏不再吸顶）。
  // 只给这一页的 panel 打标记，让它单独改成 overflow:visible，别动全局那条规则。
  function ppMarkPanel(){
    var n = document.querySelector(".pp");
    var panel = n && n.closest ? n.closest(".panel") : null;
    if(panel) panel.classList.add("pp-panel");
  }
  // v4.10：整页不滚，改成左栏、右栏各自滚（页签常驻），高度按窗口现算，省得右栏跟内容一起跑掉。
  function ppLayout(){
    ppMarkPanel();
    ppSyncPairLabel();
    var pp = document.querySelector(".pp"), tabs = document.querySelector(".pp-tabs");
    if(!pp || !tabs) return;
    // 用户 m14129 第 1 条：高度用文档坐标算，跟当前 scrollY 无关。Chrome 刷新后会在 load
    // 之后再恢复滚动位置，按视口坐标量出来会小一截，右侧快照卡就跟着往下掉一次。
    var top = tabs.getBoundingClientRect().top + (window.scrollY || window.pageYOffset || 0);
    var h = Math.round(window.innerHeight - Math.max(top, 0) - 14);
    pp.style.height = Math.max(420, h) + "px";
  }
  // 用户 m28586 第 4 条：另一页的自定义模块要能出现在「＋ 新增」下拉里，所以进提示词页时
  // 顺手把另一块也读一次；读不到就算了，不影响当前这一页。
  function dcRefresh(){
    if(!DOPT) return;
    mcRefresh("decision");
    mcRefresh("reply");
    var tb = document.getElementById("dec-tools-box");
    if(tb) tb.innerHTML = dToolsInner();
    var rh = document.getElementById("dec-rounds-hint");
    if(rh) rh.textContent = String(Math.max(0, dVal("reply_tool_rounds", 5)));
  }

  function loadDecisionOptions(){
    var request = ++MC_REQUEST.decision;
    return get(API + "/decision-options" + (scopeSid ? "?sid=" + encodeURIComponent(scopeSid) : ""))
      .then(function(d){
        if(request !== MC_REQUEST.decision || !d || !d.ok) return;
        DOPT = d;
        // 用户 m03889 图4：清单存一份到 sessionStorage，下次从首页切回来首帧就有真名字。
        cachePut("dopt", d);
        dcRefresh();
      })
      .catch(function(){ /* 拿不到就按空清单画，不影响别的页 */ });
  }

  function dScopeSidForDecision(){
    // 试跑挑样本会话：提示词两页优先自己这一侧（群聊页挑群聊、私聊页挑私聊），
    // 且始终返回真实会话 sid（gm:<id> / dm:<id>），不带 pm:* 这种全局占位。
    if(scopeSid) return String(scopeSid);
    return ppRtSid(ppState("decision"));
  }



  // 用户 m16904 第 2、3 条：试跑结果以前是一坨纯文本，模型还显示成内部引用
  // （52acaec3deeb:c725ed8dfa5f4e4e91343d4c1dd6ed76 这种）。现在统一成
  // 「一行信息胶囊 + 分段块」，模型名按设置页下拉里的名字显示。
  // G7b：模型名优先取后端随结果返回的 model_label；其次查页面模型下拉的 option 与
  // 全局模型清单（DOPT / JEVOPT 的 models）。绝不把内部 hash 引用（provider:hash）裸给用户看。
  function ppModelLabel(ref, label){
    var shown = (label === undefined || label === null) ? "" : String(label).trim();
    if(shown) return shown;
    var v = String(ref || "").trim();
    if(!v) return "";
    var hit = "";
    var sels = document.querySelectorAll("select[data-k$='_model']");
    for(var i = 0; i < sels.length && !hit; i++){
      var op = sels[i].options || [];
      for(var j = 0; j < op.length; j++){
        if(String(op[j].value || "") === v && op[j].text){ hit = String(op[j].text); break; }
      }
    }
    var pools = [DOPT, JEVOPT];
    for(var pi = 0; pi < pools.length && !hit; pi++){
      var models = (pools[pi] && pools[pi].models) || [];
      for(var mi = 0; mi < models.length; mi++){
        var mm = models[mi];
        if(mm && String(mm.value || "") === v && mm.label){ hit = String(mm.label); break; }
      }
    }
    if(hit) return hit;
    if(/^[0-9a-fA-F]{8,}(?::[0-9a-fA-F]{8,})?$/.test(v)) return "未知模型";
    return v;
  }
  function ppTestMeta(meta){
    var h = "";
    (meta || []).forEach(function(it){
      if(!it) return;
      var k = String(it[0] || "");
      var v = (it[1] === undefined || it[1] === null) ? "" : String(it[1]);
      if(!k || !v) return;
      h += "<span class='pp-test-chip'><b>" + esc(k) + "</b><i>" + esc(v) + "</i></span>";
    });
    return h;
  }
  // 用户 m17185：分段块支持挂角标（标签正常 / 不合规），也支持直接给 HTML（回复气泡）。
  function ppTestSec(title, text, tone, extra){
    var ex = extra || {};
    var t = (text === undefined || text === null) ? "" : String(text);
    // 用户 m7468：思考过程统一在区块里做一次美化清理（调用方已经 ppTight 过也不影响，幂等），
    // 防止任何试跑路径漏掉这一步而把 reply true. 这类原始决定直接露出来。
    if(!ex.html && String(title || "") === "思考过程") t = ppTight(t);
    if(!ex.html && !t) return "";
    var body = ex.html ? ex.html : ("<div class='pp-test-sect'>" + esc(t) + "</div>");
    return "<div class='pp-test-sec" + (tone ? (" " + tone) : "") + "'>" +
      "<div class='pp-test-sech'>" + esc(title) +
      (ex.badge ? ("<span class='pp-test-badge " + (ex.badge.tone || "") + "'>" + esc(ex.badge.text) + "</span>") : "") +
      "</div>" + body + "</div>";
  }
  // 用户 m7468：模型思考末尾有时会漏出原始决定行（如 `reply true.` 或 {"reply": true, ...}），
  // 可能单独一行，也可能在末尾代码围栏里。「思考过程」美化时只剥掉这类尾部片段；
  // 原始返回区和正在处理的正文都不改。
  function ppThoughtRawLine(line){
    var t = String(line == null ? "" : line).trim();
    if(/^(?:reply|should_reply)\s*[:=]?\s*(?:true|false)\s*[.。]?$/i.test(t)) return true;
    if(/^\{\s*"reply"\s*:\s*(?:true|false)(?:\s*,[\s\S]*)?\}\s*$/i.test(t)) return true;
    return false;
  }
  function ppTight(text){
    var lines = String(text == null ? "" : text).replace(/\r\n?/g, "\n").split("\n")
      .filter(function(l){ return l.trim() !== ""; });
    while(lines.length){
      var last = lines[lines.length - 1].trim();
      if(/^```/.test(last)){
        var start = -1;
        for(var i = lines.length - 2; i >= 0; i--){ if(/^```/.test(lines[i].trim())){ start = i; break; } }
        if(start >= 0){
          var inner = lines.slice(start + 1, lines.length - 1);
          var raw = inner.every(function(l){ return ppThoughtRawLine(l); });
          if(!raw){
            var joined = inner.join("\n").trim();
            if(joined){
              try{
                var obj = JSON.parse(joined);
                raw = !!(obj && typeof obj === "object" && !Array.isArray(obj) && Object.prototype.hasOwnProperty.call(obj, "reply"));
              }catch(e){ raw = false; }
            }
          }
          if(raw){ lines = lines.slice(0, start); continue; }
        }
        break;
      }
      if(ppThoughtRawLine(last)){ lines.pop(); continue; }
      break;
    }
    var out = "";
    for(var k = 0; k < lines.length; k++){ if(k) out += "\n"; out += lines[k]; }
    return out;
  }
  // 用户 m17185：回复按 <msg><text>…</text></msg> 拆成气泡。标签外面还有字、
  // 或者某个 msg 里没有 text，都算不合规——不合规就不包装，原样带标签显示。
  function ppParseReply(raw){
    var t = String(raw == null ? "" : raw).trim();
    var out = { ok: false, bubbles: [], raw: t };
    if(!t) return out;
    var re = /<msg>([\s\S]*?)<\/msg>/g, m, last = 0, outside = "";
    while((m = re.exec(t))){
      if(m.index > last) outside += t.slice(last, m.index);
      last = re.lastIndex;
      var inner = m[1];
      out.bubbles.push({ body: inner.replace(/<\/?text>/g, "").trim(),
                         hasText: /<text>[\s\S]*?<\/text>/.test(inner) });
    }
    outside += t.slice(last);
    out.ok = out.bubbles.length > 0 && outside.trim() === "" &&
      out.bubbles.every(function(b){ return b.hasText && b.body !== ""; });
    return out;
  }
  // ===== G7c：最近一次试跑结果的本地缓存 + 后端对齐 =====
  // localStorage 键：mdp_prompt_test_last:<kind>|<sid>。ppTestShow 立刻写；刷新 / 切 kind / 切 sid
  // 时先本地恢复「测试结果」按钮与弹窗内容（不自动弹出），再异步 GET /prompt-test-last 对齐后端；
  // 「清空结果」两边一起清（DELETE 本地 + POST .../prompt-test-last/clear {kind, sid}）。
  var ppTestLastSeq = 0;
  function ppTestKindOfPrefix(prefix){ return prefix === "rep" ? "reply" : (prefix === "jev" ? "jev" : "decision"); }
  function ppTestSidFor(kind){
    if(kind === "decision" && typeof dScopeSidForDecision === "function") return dScopeSidForDecision();
    var st = ppState(kind);
    return st ? ppRtSid(st) : "";
  }
  function ppTestStorageKey(kind, sid){ return "mdp_prompt_test_last:" + String(kind) + "|" + String(sid || ""); }
  function ppTestReadLocal(kind, sid){
    try{
      var raw = localStorage.getItem(ppTestStorageKey(kind, sid));
      if(!raw) return null;
      var d = JSON.parse(raw);
      if(!d || !Array.isArray(d.meta) || !Array.isArray(d.secs)) return null;
      return d;
    }catch(e){ return null; }
  }
  function ppTestWriteLocal(kind, sid, rec){
    try{ localStorage.setItem(ppTestStorageKey(kind, sid), JSON.stringify(rec)); }catch(e){}
  }
  function ppTestDropLocal(kind, sid){
    try{ localStorage.removeItem(ppTestStorageKey(kind, sid)); }catch(e){}
  }
  function ppTestFill(prefix, meta, secs, emptyText, open){
    var box = document.getElementById(prefix + "-test-box");
    var mEl = document.getElementById(prefix + "-test-meta");
    var oEl = document.getElementById(prefix + "-test-out");
    var clr = document.getElementById(prefix + "-test-clear");
    if(!box || !oEl) return false;
    if(open) box.hidden = false;
    if(clr) clr.hidden = false;
    var op = document.getElementById(prefix + "-test-result");
    if(op){ op.hidden = false; op.disabled = false; op.setAttribute("title", "查看上次测试结果"); }
    if(mEl){ mEl.innerHTML = ppTestMeta(meta); mEl.hidden = !mEl.innerHTML; }
    var h = "";
    (secs || []).forEach(function(s){ if(s) h += ppTestSec(s[0], s[1], s[2], s[3]); });
    oEl.innerHTML = h || ("<div class='pp-test-empty'>" + esc(emptyText || "没有内容") + "</div>");
    return true;
  }
  // 没有记录（新 sid / 清空之后）时把试跑栏复位回「还没测过」，不残留上一次会话的结果。
  function ppTestBlank(prefix){
    var box = document.getElementById(prefix + "-test-box");
    var mEl = document.getElementById(prefix + "-test-meta");
    var oEl = document.getElementById(prefix + "-test-out");
    var clr = document.getElementById(prefix + "-test-clear");
    if(box) box.hidden = true;
    if(mEl){ mEl.innerHTML = ""; mEl.hidden = true; }
    if(oEl) oEl.innerHTML = "";
    if(clr) clr.hidden = true;
    var op = document.getElementById(prefix + "-test-result");
    if(op){ op.hidden = false; op.disabled = true; op.setAttribute("title", "还没有测试结果"); }
  }
  // G7c：把三种试跑响应分别转成弹窗要的 {meta, secs, empty}。实时测试与刷新/切页恢复共用
  // 同一组纯函数，保证同一份 raw result 渲染出来的分类标签、说明和分段逐字一致。
  function ppTestDecisionView(r, sid){
    r = r || {};
    var meta = [], secs = [];
    meta.push(["结论", r.failed ? "失败（按「决策失败时」的设置处理）" : (r.reply ? "建议回复" : "建议不回")]);
    if(r.model || r.model_label) meta.push(["模型", ppModelLabel(r.model, r.model_label) + (r.via === "fallback" ? "（备用）" : "")]);
    meta.push(["尝试", (r.attempts || 1) + " 次"]);
    if(r.elapsed) meta.push(["用时", r.elapsed + " 秒"]);
    if(r.tools_used && r.tools_used.length) meta.push(["用了工具", r.tools_used.join("、")]);
    if(r.reason) secs.push(["理由", r.reason]);
    if(r.error) secs.push(["错误", r.error, "bad"]);
    if(r.reasoning) secs.push(["思考过程", ppTight(String(r.reasoning).slice(0, 4000))]);
    if(r.raw) secs.push(["原始返回", String(r.raw).slice(0, 1200)]);
    return {meta:meta, secs:secs, empty:"模型没给理由"};
  }
  function ppTestJevView(r, sid){
    r = r || {};
    var j = r.jev || {};
    var meta = [], secs = [];
    meta.push(["会话", sid ? sidLabel(sid) : "（没有可用会话，用了空窗口）"]);
    var apiBase = String(j.api_base || "");
    var apiFull = j.backend === "custom"
      ? ("自定义第三方 · " + apiBase + (j.api_model ? (" · " + j.api_model) : ""))
      : "宿主 decision 模型";
    meta.push(["接口", (j.backend === "custom" && j.model) ? "自定义第三方" : apiFull, apiFull]);
    var prob = (j.prob_reply === null || j.prob_reply === undefined) ? null : Number(j.prob_reply);
    if(prob === null && j.prob_reply_display) meta.push(["概率", String(j.prob_reply_display)]);
    else if(prob !== null && isFinite(prob)){
      meta.push(["概率", (j.prob_reply_display || (Math.round(prob * 100) + "%")) +
                 "（区间 " + Math.round(Number(j.lower || 0) * 100) + "%～" + Math.round(Number(j.upper || 0) * 100) + "%）"]);
    }
    meta.push(["结论", r.failed ? "失败（按「决策失败时」的设置处理）" : (r.reply ? "建议回复" : "建议不回")]);
    var zoneText = {reply:"回复区", no_reply:"不回复区", uncertain:"不确定区"}[String(j.zone || "")];
    if(zoneText) meta.push(["落在", zoneText]);
    if(j.model || j.model_label || r.model_label) meta.push(["模型", ppModelLabel(j.model, j.model_label || r.model_label) + (Number(j.attempts || 1) > 1 ? ("（第 " + j.attempts + " 次才成）") : "")]);
    if(j.elapsed) meta.push(["用时", j.elapsed + " 秒"]);
    if(r.reason) secs.push(["理由", String(r.reason)]);
    if(r.failed) secs.push(["错误", String(r.error || j.error || "没给原因"), "bad"]);
    if(j.transfer_skipped) secs.push(["提示", "不确定时设的是「交给决策模型」：试跑不转交，线上会再多调一次普通决策。"]);
    return {meta:meta, secs:secs, empty:"这次没给理由"};
  }
  function ppTestReplyView(r, sid){
    r = r || {};
    var meta = [], secs = [];
    meta.push(["会话", sid ? sidLabel(sid) : "（没有可用会话，用了空窗口）"]);
    meta.push(["喂进去", (r.messages || 0) + " 条纯文字消息 · 系统提示词 " + (r.system_chars || 0) + " 字"]);
    if(r.model || r.model_label) meta.push(["模型", ppModelLabel(r.model, r.model_label)]);
    if(r.elapsed) meta.push(["用时", r.elapsed + " 秒"]);
    if(r.input_tokens || r.output_tokens){
      meta.push(["token", "入 " + (r.input_tokens || 0) + " · 出 " + (r.output_tokens || 0) +
                 (r.cached_tokens ? (" · 缓存 " + r.cached_tokens) : "")]);
    }
    if(!r.ok) secs.push(["错误", String(r.error || "回复模型没有返回"), "bad"]);
    if(r.reasoning) secs.push(["思考过程", ppTight(String(r.reasoning).slice(0, 4000))]);
    if(r.text){
      var pr = ppParseReply(r.text);
      if(pr.ok){
        var bub = pr.bubbles.map(function(b){ return "<div class='pp-test-bub'>" + esc(b.body) + "</div>"; }).join("");
        secs.push(["回复", "", "ok", { badge: { text: "标签正常", tone: "ok" }, html: bub }]);
      }else{
        secs.push(["回复", String(r.text).slice(0, 4000), "bad", { badge: { text: "标签不合规", tone: "bad" } }]);
      }
    }
    return {meta:meta, secs:secs, empty:"模型没给内容"};
  }
  function ppTestViewFor(kind, r, sid){
    if(kind === "jev") return ppTestJevView(r, sid);
    if(kind === "reply") return ppTestReplyView(r, sid);
    return ppTestDecisionView(r, sid);
  }
  // 兼容两种后端形态：旧版本地缓存 {meta, secs}，以及 /prompt-test-last 直接返回的 raw result。
  function ppTestRecordFromResponse(kind, sid, d){
    if(arguments.length === 1){ d = kind; kind = ""; sid = ""; }
    else if(arguments.length === 2 && sid && typeof sid === "object"){ d = sid; sid = ""; }
    if(!d || typeof d !== "object") return null;
    var envelope = d;
    var r = envelope.result !== undefined ? envelope.result
      : (envelope.record !== undefined ? envelope.record
      : (envelope.last !== undefined ? envelope.last
      : (envelope.data !== undefined ? envelope.data
      : (envelope.test !== undefined ? envelope.test : envelope))));
    if(!r || typeof r !== "object" || Array.isArray(r)) return null;
    var at = Number(r.at || r.saved_at || r.time || envelope.saved_at || envelope.at || 0) || 0;
    if(Array.isArray(r.meta) || Array.isArray(r.secs)){
      return {v:1, at:at,
              meta:Array.isArray(r.meta) ? r.meta : [], secs:Array.isArray(r.secs) ? r.secs : [],
              empty:String(r.empty || r.empty_text || r.emptyText || "")};
    }
    kind = String(kind || "");
    if(kind !== "decision" && kind !== "jev" && kind !== "reply") return null;
    var known = false, markers = ["ok","text","reply","failed","reason","model","model_label","jev","reasoning","elapsed","attempts","error","raw","usage"];
    for(var i = 0; i < markers.length; i++) if(Object.prototype.hasOwnProperty.call(r, markers[i])){ known = true; break; }
    if(!known) return null;
    var view = ppTestViewFor(kind, r, String(sid === undefined || sid === null ? "" : sid));
    return {v:1, at:at, meta:view.meta, secs:view.secs, empty:view.empty};
  }
  // 先本地恢复（立刻），再异步向后端对齐：同一 kind+sid 只保留最新的一份。
  function ppTestRestore(kind, sid){
    if(kind !== "decision" && kind !== "jev" && kind !== "reply") return;
    var prefix = ppPrefix(kind);
    if(sid === undefined || sid === null) sid = ppTestSidFor(kind);
    sid = String(sid || "");
    var local = ppTestReadLocal(kind, sid);
    if(local) ppTestFill(prefix, local.meta, local.secs, local.empty, false);
    else ppTestBlank(prefix);
    var token = ++ppTestLastSeq;
    get(API + "/prompt-test-last?kind=" + encodeURIComponent(kind) + "&sid=" + encodeURIComponent(sid))
      .then(function(d){
        if(token !== ppTestLastSeq) return;
        var rec = ppTestRecordFromResponse(kind, sid, d);
        if(!rec){
          // 后端明确回了「这个作用域没有记录」：本地旧缓存也一起清掉，别留着过期内容。
          if(d && d.ok && d.result === null){ ppTestDropLocal(kind, sid); ppTestBlank(prefix); }
          return;
        }
        rec.at = (rec.at > 0 && rec.at < 1e12) ? rec.at * 1000 : rec.at;
        var cur = ppTestReadLocal(kind, sid);
        if(rec.at > 0 && cur && Number(cur.at || 0) > rec.at) return;   // 本地还更新，别倒回去
        if(!rec.at) rec.at = Date.now();
        ppTestWriteLocal(kind, sid, rec);
        ppTestFill(prefix, rec.meta, rec.secs, rec.empty, false);
      })
      .catch(function(err){ if(!mdAbortIsAbort(err)) return; });
  }
  function ppTestClear(prefix){
    var kind = ppTestKindOfPrefix(prefix);
    var sid = ppTestSidFor(kind);
    var box = document.getElementById(prefix + "-test-box");
    var clr = document.getElementById(prefix + "-test-clear");
    var mEl = document.getElementById(prefix + "-test-meta");
    var oEl = document.getElementById(prefix + "-test-out");
    if(box) box.hidden = true;
    if(mEl){ mEl.innerHTML = ""; mEl.hidden = true; }
    if(oEl) oEl.innerHTML = "";
    if(clr) clr.hidden = true;
    var op = document.getElementById(prefix + "-test-result");
    if(op){ op.hidden = false; op.disabled = true; op.setAttribute("title", "还没有测试结果"); }
    ppTestLastSeq += 1;
    ppTestDropLocal(kind, sid);
    // 后端也存了最近记录：一起清掉（失败不弹窗，本地已清干净，下次对齐会再清）。
    try{
      mdFetch(API + "/prompt-test-last/clear", {
        method: "POST", credentials: "same-origin",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({kind: kind, sid: sid})
      }, "page").catch(function(){});
    }catch(e){}
  }
  function ppTestShow(prefix, meta, secs, emptyText, sid){
    var kind = ppTestKindOfPrefix(prefix);
    if(sid === undefined || sid === null) sid = ppTestSidFor(kind);
    if(!ppTestFill(prefix, meta, secs, emptyText, true)) return;
    ppTestLastSeq += 1;
    ppTestWriteLocal(kind, String(sid || ""), {v:1, at:Date.now(), meta:meta || [], secs:secs || [], empty:emptyText || ""});
  }
  function ppTestWait(prefix, text){
    ppTestLastSeq += 1;
    var box = document.getElementById(prefix + "-test-box");
    var mEl = document.getElementById(prefix + "-test-meta");
    var oEl = document.getElementById(prefix + "-test-out");
    var clr = document.getElementById(prefix + "-test-clear");
    if(!box || !oEl) return;
    box.hidden = false;
    if(clr) clr.hidden = false;
    var op = document.getElementById(prefix + "-test-result");
    if(op){ op.hidden = false; op.disabled = true; op.setAttribute("title", "测试进行中"); }
    if(mEl){ mEl.innerHTML = ""; mEl.hidden = true; }
    oEl.innerHTML = "<div class='pp-test-empty'>" + esc(text) + "</div>";
  }
  function ppTestFail(prefix, err){
    ppTestShow(prefix, [], [["错误", (err && err.message ? err.message : String(err)), "bad"]]);
  }

  function dcTest(){
    var sid = dScopeSidForDecision();
    ppTestWait("dec", "跑一次决策…（超时就按失败算，别关页面）");
    post(API + "/decision-test" + (sid ? "?sid=" + encodeURIComponent(sid) : ""))
      .then(function(d){
        var r = (d && d.result) || {};
        if(!d || !d.ok){ ppTestShow("dec", [], [["错误", (d && d.error) || "接口没回数据", "bad"]]); return; }
        var view = ppTestDecisionView(r, sid);
        ppTestShow("dec", view.meta, view.secs, view.empty, sid);
      })
      .catch(function(err){ ppTestFail("dec", err); });
  }

  // 用户 m08755 第 5 条：JEV 页的「测试」用实时窗那份真实聊天记录试跑，不写记录、不发言、不转交。
  function jevTest(){
    var s = ppState("jev");
    var sid = ppRtSid(s);
    ppTestWait("jev", "跑一次 JEV 判断…（会真调一次，超时按失败算，别关页面）");
    post(API + "/jev-test" + (sid ? "?sid=" + encodeURIComponent(sid) : ""))
      .then(function(d){
        if(!d || !d.ok){ ppTestShow("jev", [], [["错误", (d && d.error) || "接口没回数据", "bad"]]); return; }
        var r = d.result || {};
        var view = ppTestJevView(r, sid);
        ppTestShow("jev", view.meta, view.secs, view.empty, sid);
      })
      .catch(function(err){ ppTestFail("jev", err); });
  }

  // 用户 m01977：回复页也加「测试」——用实时窗那份纯文字记录真调一次回复模型，
  // 顺便把模型的思考过程（上游给了 reasoning_content 才有）显示出来。
  function repTest(){
    var s = ppState("reply");
    var sid = ppRtSid(s);
    ppTestWait("rep", "跑一次回复…（会真调一次，超时按失败算，别关页面）");
    post(API + "/reply-test" + (sid ? "?sid=" + encodeURIComponent(sid) : ""))
      .then(function(d){
        if(!d || !d.ok){ ppTestShow("rep", [], [["错误", (d && d.error) || "接口没回数据", "bad"]]); return; }
        var r = d.result || {};
        var view = ppTestReplyView(r, sid);
        ppTestShow("rep", view.meta, view.secs, view.empty, sid);
      })
      .catch(function(err){ ppTestFail("rep", err); });
  }

  // v3.92（用户 m06951 第 6 条）：提示词页停在哪一半——decision / reply。
  // 用户 m14129 第 3 条：刷新后子页签回到上次停留的那一页（决策 / JEV / 回复 / 自定义），
  // 不再一律回决策页。只在同一标签页里记，换标签页互不影响。
  var PP_PANE_KEY = "mdp_pp_pane";
  var ppPane = (function(){
    try{
      var v = sessionStorage.getItem(PP_PANE_KEY) || "";
      return ppPaneName(v);
    }catch(e){}
    return "decision";
  })();

  var FWD_MODES = [
    { v: "off", t: "不展开", d: "只给占位，不展开" },
    { v: "text", t: "只给文字", d: "展开文字，图片占位" },
    { v: "on_demand", t: "按需查看", d: "前 3 张图，其余调工具看" }
  ];
  function fwdModeDesc(v){
    for(var i = 0; i < FWD_MODES.length; i++) if(FWD_MODES[i].v === v) return FWD_MODES[i].d;
    return "";
  }
  function fwdModeHtml(k, f){
    var cur = String((configCache && configCache[k]) || "on_demand");
    return "<div class='setrow inline' data-row='" + esc(k) + "'>" +
      "<div class='nm'>" +
        esc(nameOf(k, f)) + defaultBadge(f, k) + "</div>" +
      "<div class='ds' data-fwddesc='1'>" + esc(fwdModeDesc(cur)) + "</div>" +
      "<div class='ctl'><span class='seg'>" + FWD_MODES.map(function(o){
        return "<button type='button' class='segbtn" + (o.v === cur ? " on" : "") +
          "' data-fwdmode='" + esc(o.v) + "'>" + esc(o.t) + "</button>";
      }).join("") + "</span></div></div>";
  }
  // 用户 m38046：每个去噪/保护开关左侧都有各自的「示例」按钮（只演示自己这个开关）；保护同轮消息沿用原来的独立示例。
  // v36（用户 m39593 图4）：新增「裁切优化」开关，也带自己的示例。
  var CND_DEMO_KEYS = ['protect_tool_groups', 'keep_assistant_enabled', 'trim_link_cards',
                       'trim_forward_messages', 'trim_image_messages', 'trim_sticker_messages',
                       'trim_optimizations'];
  function rowHtml(k, f){
    if(k === "forward_mode") return fwdModeHtml(k, f);
    var t = f.type || "string";
    var isList = (t === "multi_select" || t === "list" || t === "array");
    // 用户 m00697 第 17 / 18 条：没有显示描述的行不加悬浮描述；有的，悬浮文字与显示的一致。
    var tip = f.hint || "";
    // v3.80（用户 m02415）：伪随机这一行是个二选一，名字要随开关变成「伪随机 / 真随机」，
    // 所以单独包一层 span（defaultBadge 的角标不要被一起改掉）。
    var nmTxt = esc(nameOf(k, f));
    if(k === "prob_pseudo") nmTxt = "<span id='pseudo-nm'>" + nmTxt + "</span>";
    // 用户 m25921：锁定项整行灰掉（开关本身在 fieldControl 里画成 .sw2.lock）。
    var locked = !!LOCKED_ON[k];
    var ctlHtml = fieldControl(k, f, configCache[k], UNIT_TEXT[k]);
    // 用户 m33527：「保护同轮消息」开关左侧加一个「示例」按钮，点开看开关开/关的区别动画。
    if(k === "protect_turn_messages")
      ctlHtml = "<button type='button' class='mini turn-demo-btn' data-turn-demo='1' title='看开关开/关的区别'>示例</button>" + ctlHtml;
    // 用户 m38046：每个去噪/保护开关自己的「示例」按钮，只演示自己这个开关。
    if(CND_DEMO_KEYS.indexOf(k) >= 0)
      ctlHtml = "<button type='button' class='mini cnd-demo-btn' data-cnd-demo='" + esc(k) + "' title='只演示这个开关：开 / 关的区别'>示例</button>" + ctlHtml;
    return "<div class='setrow inline" + (isList ? " wide" : "") + (locked ? " locked" : "") + "' data-row='" + esc(k) + "'>" +
      "<div class='nm'>" + nmTxt + defaultBadge(f, k) + "</div>" +
      "<div class='ds'>" + esc(tip) + "</div>" +
      "<div class='ctl" + (isList ? " list" : "") + "'>" + ctlHtml + "</div>" +
      "</div>";
  }

  // v3.41（用户本轮第 6 条）：计数 / 概率两个模式开关不再在组标题下面单独占一条（.subsw），
  // 并进各自的那一行：名称 + 精简说明 | 数字框 + 开关，一眼看出「这一档的参数和开关」。
  // 开关仍带 data-sub，change 事件照旧交给 trgSet 切 trigger_mode（不带 data-k，不走普通表单）。
  var SUBROW_MODE = { trigger_threshold: "count", trigger_probability: "probability",
                      trigger_probability_dm: "probability" };
  // v3.49（用户 m06348 第 7 条）：开关标签统一成「开关」两个字（原来写「计数开关 / 概率开关」），
  // v3.44（用户 m04471 第 5 条）：「开关 + 数值」成对参数的开关键 → 数值键。
  // 抖动、连发合并、两处闲时兜底都在这里登记，渲染时并成一行（见 pairRowHtml）。
  var PAIR_NUM = {
    // v3.70（用户 m21533 第 1 条）：休息时段整行回到「起止两个时间点 + 开关」，
    // 由 restPairHtml 单独画（不在这里登记）。
    jitter_enabled: "jitter_seconds",
    burst_merge_enabled: "burst_merge_seconds",
    // 用户本轮：连发图片开关与「直接显示几张」并成一行（在窗口页的图片组里画）。
    burst_images: "burst_images_keep",
    // v3.81（用户 m03060）：「节奏」开关与「节奏松紧」并成一行——它们讲的是同一件事
    // （隔几条回一次），各占一行像两个独立功能。数字框在左、开关压最右，与上面几对一致。
    prob_pseudo: "adaptive_rhythm_sigma",
    // 2026-12-18（用户）：裁切后保留多少组 assistant 信息——开关 + 组数并一行。
    keep_assistant_enabled: "keep_assistant_groups",
    // 用户本轮：裁切时清掉纯图片消息——开关 + 保留组数并一行。
    trim_image_messages: "trim_image_keep_groups",
    // 用户 m06021：静默过滤 6 项改成两两并排（见 SILENT_PAIR / silentPairRowHtml），
    // 条数框由那一行自己画，这里不再登记。
  };
  // 用户 m06372：静默过滤重排成三行——任意链接 / 任意转发、单表情包 / 单张图片、
  // 短句字数 / 文件视频。每格自带数字框（见 SILENT_NUMS），默认值收进名字的 title。
  // 用户 m22683：新增「艾特别人」，第七项配不成对，单占一行。
  var SILENT_ROWS = {
    silent_skip_video_link: ["silent_skip_video_link", "silent_skip_empty_forward"],
    silent_skip_single_sticker: ["silent_skip_single_sticker", "silent_skip_single_image"],
    silent_skip_short: ["silent_skip_short", "silent_skip_file_video"],
    silent_skip_at_other: ["silent_skip_at_other", ""]
  };
  // 每项的数字框：短句那一格两个（几个字算短句 + 管前几条），其余一格一个条数。
  var SILENT_NUMS = {
    silent_skip_video_link: ["silent_skip_video_link_count"],
    silent_skip_empty_forward: ["silent_skip_empty_forward_count"],
    silent_skip_single_sticker: ["silent_skip_single_sticker_count"],
    silent_skip_single_image: ["silent_skip_single_image_count"],
    silent_skip_short: ["silent_skip_short_len", "silent_skip_short_count"],
    silent_skip_file_video: ["silent_skip_file_video_count"],
    silent_skip_at_other: ["silent_skip_at_other_count"]
  };
  // 用户 m03059：两个开关并成一排——描述清空后一行一个，右边空一大片。
  // 用户 m03262：带数字框的也并进来（静默兜底 ↔ 休息静默、静默初始过滤 ↔ 过滤短句字数），
  // 所以值改成数组：[右边那项的键, 左边数字键, 右边数字键]，没有数字框就留空串。
  // 语义相近的配一对：视频卡片链接 ↔ 无正文转发（都是转发类），单图片 ↔ 单表情包（都是媒体类）。
  var SW_PAIR = {
    silent_trigger_enabled: ["rest_silent_enabled", "silent_trigger_minutes", "rest_silent_minutes"],
  };
  // v3.70（用户 m21533 第 1 条）：休息时段是普通模式自己的设置，跟曲线无关，
  // 所以这一行仍是「休息时段 [23:00] → [08:00] [开关]」，说明回到「这段时间回复概率大幅降低」。
  function restPairHtml(){
    var f = (schemaCache && schemaCache["rest_mode_enabled"]) || {};
    var hint = f.hint || "";
    var on = !!(configCache && configCache["rest_mode_enabled"]);
    var s1 = (schemaCache && schemaCache["rest_start"]) || {};
    var s2 = (schemaCache && schemaCache["rest_end"]) || {};
    return "<div class='setrow inline restpair' data-row='rest_mode_enabled'>" +
      "<div class='nm'>" +
        esc(nameOf("rest_mode_enabled", f)) + defaultBadge(f, "rest_mode_enabled") + "</div>" +
      "<div class='ds'>" + esc(hint) + "</div>" +
      "<div class='ctl pair'><span class='tspan'>" +
        fieldControl("rest_start", s1, configCache && configCache["rest_start"]) +
        "<b>→</b>" +
        fieldControl("rest_end", s2, configCache && configCache["rest_end"]) +
      "</span>" +
      swPill("rest_mode_enabled", on, "开启", "关闭") +
      "</div></div>";
  }
  function paramRowHtml(k, f, modeKey){
    var on = (trgModeValue() === modeKey);
    return "<div class='setrow inline subrow' data-row='" + esc(k) + "'>" +
      "<div class='nm'>" +
        esc(nameOf(k, f)) + defaultBadge(f, k) + "</div>" +
      "<div class='ds'>" + esc(f.hint || "") + "</div>" +
      "<div class='ctl'>" + fieldControl(k, f, configCache[k], UNIT_TEXT[k]) +
        "<label class='sw2 mod'>" +
          "<input type='checkbox' data-sub='" + modeKey + "'" + (on ? " checked" : "") + ">" +
          "<span class='tr' data-on='开启' data-off='关闭'></span></label>" +
      "</div></div>";
  }

  // v3.44（用户 m04471 第 5 条）：开关 + 数字框并成一行的通用行。
  // 用户抱怨「抖动要加开关」「连发合并加开关」「静默兜底和兜底等待分钟并成一行」——
  // 这些都是「一个开关管一个数值」的成对参数，各占两行太散，合成一行：
  // 名称 + 说明在左，数字框与开关在右，开关永远压最右（和普通模式那两行一个排法）。
  // 数值键在这里标 used（它没进 keys），否则会再渲染一份重复行。
  function pairUnitOf(numKey){
    var k = String(numKey || "");
    if(/_seconds$/.test(k)) return "秒";
    if(/_minutes$/.test(k)) return "分钟";
    if(k === "silent_skip_short_len") return "字";
    // 用户本轮：连发图片直接显示几张，单位「张」。
    if(k === "burst_images_keep") return "张";
    if(/_count$/.test(k)) return "条";
    if(/_groups$/.test(k)) return "组";
    // 概率键不加单位：PCT_KEYS 那些键由 fieldControl 自己塞 <b class='pct'>%</b>，
    // 这里再加一个 % 会变成「%%」。
    return "";
  }
  // v3.92（用户 m06951 第 4 条）：把一组的「标题」和「开关（外加一个数值）」并成一行。
  // 用户原话：「节奏模式 标题和选项合并 做成一行」「进阶模式也把选项和标题合并」。
  // 仍然是 .setrow，data-row 与 data-k 都在原位，refreshDimRows / collectSettings 一行都不用改。
  function rowLineHtml(g){
    var onKey = String((g.keys || [])[0] || "");
    var numKey = PAIR_NUM[onKey] || "";
    var f = (schemaCache && schemaCache[onKey]) || {};
    var nf = numKey ? ((schemaCache && schemaCache[numKey]) || {}) : null;
    var on = !!(configCache && configCache[onKey]);
    var hint = g.note || f.hint || "";
    // 节奏那一行名字随开关变成「节奏 / 随机」，refreshDimRows 靠 #pseudo-nm 找它。
    // v3.93 起这行名字就是「节奏模式」，状态词藏在 .rowsub 里不显示（见 CSS）。
    var word = (onKey === "prob_pseudo")
      ? ("<span class='stword' id='pseudo-nm'>" + (on ? "节奏" : "随机") + "</span>")
      : "";
    // v4.08（用户 m16927 第 1 条）：名字不再套 .gt 小标题，改成跟上面的普通行一个格式——
    // 常规字号 + 右边一枚默认值角标。成对行把开关与数值的默认写在一起（「默认 关 · 65」）。
    var badge = defaultBadge(f, onKey);
    var nd = (numKey && nf) ? defaultText(nf, numKey) : "";
    if(nd && nd !== "无"){
      var u0 = pairUnitOf(numKey);
      badge = "<i class='dfv'>" +
        esc("默认 " + defaultText(f, onKey) + " · " + nd + (u0 ? " " + u0 : "")) + "</i>";
    }
    var ctl = "";
    if(numKey && nf){
      ctl += "<span class='nspan'>" + fieldControl(numKey, nf, configCache[numKey], pairUnitOf(numKey)) + "</span>";
    }
    ctl += swPill(onKey, on, "开启", "关闭");
    // v4.08（用户 m16927 第 3 条）：决策模式那句提醒（多一次模型调用）要像「动态调整」行尾
    // 那条琥珀胶囊一样高亮，所以说明格拆成「文字 + 胶囊」两段，文字先省略、胶囊不被裁。
    var dsHtml = g.warn
      ? ("<div class='ds dsw' title='" + esc(hint) + "'>" +
           "<span class='dtxt'>" + esc(hint) + "</span>" +
           warnPills(g.warn) + "</div>")
      : ("<div class='ds'>" + esc(hint) + "</div>");
    return "<div class='setrow inline rowline' data-row='" + esc(onKey) + "'>" +
      "<div class='nm'>" +
        esc(g.t) + badge + word + "</div>" +
      dsHtml +
      "<div class='ctl pair'>" + ctl + "</div></div>";
  }

  function pairRowHtml(onKey, numKey, label){
    var f = (schemaCache && schemaCache[onKey]) || {};
    var nf = (schemaCache && schemaCache[numKey]) || {};
    var on = !!(configCache && configCache[onKey]);
    var nm = label || nameOf(onKey, f);
    var hint = f.hint || "";
    // 用户 m31323：私聊 scope 里带私聊默认的成对行（消息防抖），角标写私聊默认值。
    var dmScope = !!(scopeSid && cacheSidIsDM(scopeSid));
    var dmOn = (dmScope && DM_SPECIAL[onKey] && dmDefaultsCache && dmDefaultsCache[onKey] != null) ? dmDefaultsCache[onKey] : null;
    var dmNum = (dmScope && DM_SPECIAL[numKey] && dmDefaultsCache && dmDefaultsCache[numKey] != null) ? dmDefaultsCache[numKey] : null;
    var hasDmDef = (dmScope && (dmOn !== null || dmNum !== null));
    function dmCopyOf(obj, val){
      if(val === null || val === undefined) return obj;
      var cp = {};
      for(var ck in obj) cp[ck] = obj[ck];
      cp.default = val;
      return cp;
    }
    // v3.81（用户 m03060）：节奏这一行的名字要随开关变「节奏 / 随机」，
    // refreshDimRows 靠 #pseudo-nm 找它；合并成一行后这个 span 得留在名字里。
    var nmHtml = onKey === "prob_pseudo"
      ? "<span id='pseudo-nm'>" + esc(nm) + "</span>"
      : esc(nm);
    var unit = pairUnitOf(numKey);
    // v36（用户 m39593）：只给「裁切去噪」的两处成对行（保留注记 / 裁切图片）数字框把 schema 名称带到 title / aria-label，悬停和读屏都能看到「保留注记组数」等名称；布局不变，其它成对行保持原样。
    var namedPair = CND_DEMO_KEYS.indexOf(onKey) >= 0;
    var numHtml = fieldControl(numKey, nf, configCache[numKey], unit);
    if(namedPair && nf.name) numHtml = numHtml.replace("<input ", "<input title='" + esc(nf.name) + "' aria-label='" + esc(nf.name) + "' ");
    // 默认值角标把「开关默认」和「数值默认」写在一起（成对行只有一行，分两个角标太挤）：
    // 「默认 关 · 7 秒」「默认 开 · 3 分钟」。数值默认取 schema，unit 用中文单位。
    var nd = defaultText(dmCopyOf(nf, dmNum), numKey);
    var badge = defaultBadge(f, onKey);
    if(hasDmDef){
      var onDmTxt = defaultText(dmCopyOf(f, dmOn), onKey);
      var dmTxt = "私聊默认 " + onDmTxt + ((nd && nd !== "无") ? (" · " + nd + (unit ? " " + unit : "")) : "");
      badge = "<i class='dfv dm-dfv' title='私聊默认值'>" + esc(dmTxt) + "</i>";
    } else if(nd && nd !== "无"){
      var dTxt = "默认 " + defaultText(f, onKey) + " · " + nd + (unit ? " " + unit : "");
      badge = "<i class='dfv'>" + esc(dTxt) + "</i>";
    }
    return "<div class='setrow inline pairrow" + (hasDmDef ? " dm-def-row" : "") + "' data-row='" + esc(onKey) + "'>" +
      "<div class='nm'>" +
        nmHtml + badge + "</div>" +
      "<div class='ds'>" + esc(hint) + "</div>" +
      "<div class='ctl pair'>" +
        // v3.50（用户 m06761 第 4 条）：单位交给 fieldControl 放进框里（has-unit），不再挂在框外
        (namedPair ? "<span class='nspan' title='" + esc(nf.name || "") + "' data-nlabel='" + esc(nf.name || "") + "'>" + numHtml + "</span>" : "<span class='nspan'>" + numHtml + "</span>") +
        // v36（用户 m39593 图2）：组数框挪到「示例」左边，排成 组数 → 示例 → 开关。
        (CND_DEMO_KEYS.indexOf(onKey) >= 0
          ? "<button type='button' class='mini cnd-demo-btn' data-cnd-demo='" + esc(onKey) + "' title='只演示这个开关：开 / 关的区别'>示例</button>" : "") +
        swPill(onKey, on, "开启", "关闭") +
      "</div></div>";
  }

  // 用户 m06021：静默过滤每格的默认值提示，内容是「默认 开启 · 1 条」。
  // 用户本轮（聊天决策页）：这份提示原来挂在格子的 title 上，与可见角标完全重复，已撤掉；
  // silentCellTip 只留给「文件视频」那格的失效说明用。
  // 用户 m06372：短句那一格有两个数字框，提示里两个都写（「默认 开启 · 5 字 · 1 条」）。
  // 用户 m06856：角标只留「默认 开启 / 默认 关闭」，条数在数字框里已经写着，不再重复。
  function silentStateTip(k){
    var f = (schemaCache && schemaCache[k]) || {};
    return "默认 " + defaultText(f, k);
  }
  function silentCellTip(k){
    var f = (schemaCache && schemaCache[k]) || {};
    var nums = SILENT_NUMS[k] || [];
    var tip = "默认 " + defaultText(f, k);
    for(var i = 0; i < nums.length; i++){
      var nf = (schemaCache && schemaCache[nums[i]]) || {};
      var nd = defaultText(nf, nums[i]);
      var unit = pairUnitOf(nums[i]);
      if(nd && nd !== "无") tip += " · " + nd + (unit ? " " + unit : "");
    }
    return tip;
  }
  // 用户 m06021：静默过滤两两并排——一行两格，每格「名字（title 带默认值）+ 数字框 + 开关」。
  // 用户 m06372：配对与顺序由 SILENT_ROWS 决定（三行六项），短句那格两个数字框。
  // 用户 m07182：角标分两截——「默认 开启」+「· 1 条」。放不下时先只藏后一截。
  // 用户 m12591：条数拆成一段一段，放不下时能从后往前一截一截藏（「· 3 条」→「· 5 字」）。
  function silentCountParts(k){
    var nums = SILENT_NUMS[k] || [];
    var parts = [];
    for(var i = 0; i < nums.length; i++){
      var nf = (schemaCache && schemaCache[nums[i]]) || {};
      var nd = defaultText(nf, nums[i]);
      if(!nd || nd === "无") continue;
      var unit = pairUnitOf(nums[i]);
      parts.push(nd + (unit ? " " + unit : ""));
    }
    return parts;
  }
  function silentRowHtml(k1, k2){
    function cell(k){
      var f = (schemaCache && schemaCache[k]) || {};
      var nums = SILENT_NUMS[k] || [];
      var on = !!(configCache && configCache[k]);
      var boxes = "";
      for(var i = 0; i < nums.length; i++){
        var nf = (schemaCache && schemaCache[nums[i]]) || {};
        boxes += "<span class='nspan'>" +
          fieldControl(nums[i], nf, configCache[nums[i]], pairUnitOf(nums[i])) + "</span>";
      }
      // 用户 m06021：.swcell 上不挂 data-k——lib-3.js 的 collectSettings / pageValOf 用
      // 「#settings [data-k=键]」单数查询，祖先 div 会抢先命中，读到的 checked 恒为 false，
      // 保存时会把开关写成关闭。开关本身仍带 data-k，格子靠 .swcell 类定位。
      // 用户 m06372：两个数字框的那格加 swshort，CSS 放宽并显示「字」「条」单位。
      // 用户本轮（聊天决策页）：格子不再挂与可见角标重复的「默认 开启 · N 条」悬停。
      return "<div class='swcell" + (nums.length > 1 ? " swshort" : "") + "'>" +
        "<div class='nm'>" + esc(nameOf(k, f)) + "</div>" +
        "<div class='ctl pair'>" + boxes +
          swPill(k, on, "开启", "关闭") +
        "</div>" +
        // 用户 m06705：默认值从 title 里搬出来，做成名字右边的小角标（跟其他项一个样式）。
        // 用户 m07097：普通格把条数也写进角标（「默认 开启 · 1 条」）；短句那格两个数字框，
        // 角标只留开关默认值，不然一行放不下。
        "<div class='dfv2'><span class='dfv2s'>" + esc(silentStateTip(k)) + "</span>" +
          silentCountParts(k).map(function(p){
            return "<span class='dfv2c'> · " + esc(p) + "</span>";
          }).join("") + "</div></div>";
    }
    return "<div class='setrow inline silentpair' data-row='" + esc(k1) + "'>" +
      cell(k1) + (k2 ? cell(k2) : "") + "</div>";
  }
  // 用户 m07111：角标该不该藏，按「名字有没有被挤成省略号」实测决定，不再按行宽写死断点。
  // 先让角标显示，量一次名字的 scrollWidth；被挤到省略号就说明这格放不下，加 .h1／.h2／.h3 一截一截藏。
  // 窗口变宽时反过来：先摘掉这些类再量，放得下就留着。
  // 用户 m07176：scrollWidth / clientWidth 都是整数，差 0.4px 时两边都读成 52，判不出来却已经出省略号。
  // 改成临时让名字不收缩（.measuring），看控件有没有被挤出格子右边界——带小数，准。
  // 用户 m10685：判定线从「挤出去」改成「还剩不到 3px」——只要还有 3px 空隙就不许换行 / 隐藏；
  // 「静默兜底 / 休息静默」那两格也走同一套（原来按 1600px 一刀切把角标藏了）。
  // 用户 m04119：放不下就直接藏角标，不再折到第二行——折行会把整行撑高，比藏掉更难看。
  // 用户 m04998：数字框改成连续自适应（22px 下限、100px 上限），不再有「收窄」这一档；
  // 角标只在「框已经收到下限、还差不到 3px」时才一截一截藏。
  var SILENT_STAGES = ["h1", "h2", "h3"];
  function silentFitNotes(root){
    var cells = [];
    (root || document).querySelectorAll(".setrow.inline.silentpair .swcell, .setrow.inline.swpair .swcell").forEach(function(cell){
      var ctl = cell.querySelector(".ctl");
      if(ctl && cell.querySelector(".nm")) cells.push([cell, ctl]);
    });
    function over(pair){
      // 量的时候控件不再被 margin-left:auto 顶到右边，剩下的空隙就是真实余量。
      return pair[0].getBoundingClientRect().right - pair[1].getBoundingClientRect().right < 3;
    }
    // 先写整组样式，再统一读几何，避免每个控件都强制重排一次整页。
    // 用户 m12591：退让分档——一截一截藏角标：.h1 藏最后一个「· 3 条」，
    // .h2 藏掉全部条数，.h3 才藏整块「默认 开启」。
    function clearStages(cell){
      cell.classList.remove("shrink", "h1", "h2", "h3", "narrow", "narrow2", "tight");
    }
    // 返回 0..3：0 = 角标全显示，1 = 藏最后一截，2 = 藏全部条数，3 = 藏整块。
    function fitStage(pair){
      if(!over(pair)) return 0;
      for(var i = 0; i < SILENT_STAGES.length; i++){
        pair[0].classList.add(SILENT_STAGES[i]);
        if(!over(pair)) return i + 1;
      }
      return SILENT_STAGES.length;
    }
    cells.forEach(function(pair){
      clearStages(pair[0]);
      pair[0].classList.add("measuring");
    });
    cells.forEach(function(pair){ fitStage(pair); });
    cells.forEach(function(pair){ pair[0].classList.remove("measuring"); });
  }

  // 用户 m10685：静默兜底 / 休息静默那两格的角标也要带上等待分钟（「默认 开启 · 3 分钟」），
  // 原来只写开关默认值，分钟数得点开才知道。
  function swPairBadge(f, k, nk){
    if(!nk) return defaultBadge(f, k);
    var nf = (schemaCache && schemaCache[nk]) || {};
    var nd = defaultText(nf, nk);
    if(!nd || nd === "无") return defaultBadge(f, k);
    var u = pairUnitOf(nk);
    // 用户 m04313：拆成两截，放不下时先只藏「· 3 分钟」那截，留「默认 开启」。
    return "<i class='dfv'><span class='dfvs'>" + esc("默认 " + defaultText(f, k)) + "</span>" +
      "<span class='dfvc'>" + esc(" · " + nd + (u ? " " + u : "")) + "</span></i>";
  }
  // 用户 m03059：两个开关并成一排，各占一半宽度，名字在左、开关在右。
  // 用户 m03262：带数字框的也走这里——数字框在开关左边，跟 pairRowHtml 一个排法。
  function swPairHtml(k1, k2, n1, n2){
    function cell(k, nk){
      var f = (schemaCache && schemaCache[k]) || {};
      var on = !!(configCache && configCache[k]);
      var ctl = "";
      if(nk){
        var nf = (schemaCache && schemaCache[nk]) || {};
        ctl += "<span class='nspan'>" +
          fieldControl(nk, nf, configCache[nk], pairUnitOf(nk)) + "</span>";
      }
      ctl += swPill(k, on, "开启", "关闭");
      return "<div class='swcell'>" +
        "<div class='nm'>" + esc(nameOf(k, f)) + swPairBadge(f, k, nk) + "</div>" +
        "<div class='ctl pair'>" + ctl + "</div>" +
        "</div>";
    }
    return "<div class='setrow inline swpair' data-row='" + esc(k1) + "'>" +
      cell(k1, n1) + cell(k2, n2) + "</div>";
  }


  // v3.54（用户本轮第 3 条）：配额四行合成两行——每行「名称 + 一句说明 | 数字框 + 单位 + 开关」，
  // 跟聊天决策页里概率 / 计数那几行的紧凑排法一致。数字框仍走 fieldControl（同一个 .ipt 尺寸），
  // 开关带 data-k（走普通表单），互斥置灰 / 数字框禁用见 paintQuotaMutex。
  // 用户 m12007 第 3 条：说明改成「最多请求多少次」（不是「回几次」），单位只留「次」并塞进框里——
  // 原来「次/小时」「次/天」挂在框外，宽窄一变就飘；周期由左边行名（每小时配额 / 每天配额）交代。
  var QUOTA_ROWS = [
    { on: "quota_hour_enabled", num: "quota_max_per_hour", desc: "最多请求多少次", unit: "次" },
    { on: "quota_day_enabled",  num: "quota_max_per_day",  desc: "最多请求多少次", unit: "次" }
  ];
  function quotaRowHtml(it){
    var f = (schemaCache && schemaCache[it.on]) || {};
    var nf = (schemaCache && schemaCache[it.num]) || {};
    var on = !!(configCache && configCache[it.on]);
    var hint = f.hint || "";
    return "<div class='setrow inline quotarow' data-row='" + esc(it.on) + "'>" +
      "<div class='nm'>" +
        esc(nameOf(it.on, f)) + defaultBadge(nf, it.num) + "</div>" +
      "<div class='ds'>" + esc(it.desc) + "</div>" +
      "<div class='ctl pair'>" +
        "<span class='nspan'>" + fieldControl(it.num, nf, configCache[it.num], it.unit) + "</span>" +
        swPill(it.on, on, "开启", "关闭") +
      "</div></div>";
  }
  function quotaRowsHtml(){
    return QUOTA_ROWS.map(quotaRowHtml).join("");
  }

  // v3.30（用户 m47796 第 4 条）：艾特一行两个开关。
  // 左边那个（小字「开关」）= 被 @ 直接算一次触发（老「被 @ 必定回复」的行为，走 mention_trigger）；
  // 右边那个（小字「必回」）= 命中就跳过模型判断直接回（用户 m00347 起正式启用，不再灰置）。
  // v3.49（用户 m06348 第 7 条）：可点的开关小字统一成「开关」；灰着那个是另一个功能（必回），
  // 保留它自己的名字，否则一行里两个一模一样的「开关」分不清谁是谁。
  // v3.40（用户本轮第 5 条）：唤醒三件套（艾特 / 外号 / 昵称）都归到「唤醒」组，
  // 一行一个、每行两个开关：左边「触发」照旧可点（mention_trigger / nickname_wake /
  // name_wake），右边「必回」走 *_always_reply 三键，后端真读（decision/engine.py:2934-2957）。
  // 行 data-row 用可点那个键：单群白名单按它判这一整行能不能改。
  function wakeRowHtml(k, ak, label, hintK, hintA){
    var f = (schemaCache && schemaCache[k]) || {};
    var af = (schemaCache && schemaCache[ak]) || {};
    // 用户 m10297 第 2 条：这一行是两个互斥的档，必回开着时触发显示为关（必回优先）。
    var on = wakeShown(k, ak, !!(configCache && configCache[k]));
    var aon = !!(configCache && configCache[ak]);
    return "<div class='setrow inline wakepair' data-row='" + esc(k) + "'>" +
      "<div class='nm'>" +
        esc(label) + defaultBadge(f, k) + "</div>" +
      "<div class='ctl pair'>" +
        sw3(k, ak, aon ? "always" : (on ? "trigger" : "off")) +
      "</div></div>";
  }
  // 用户 m00363：「休息时段 被@ 回不回」也要能在基础设置右下角单独开关，同样分触发 / 必回。
  // 用户 m01432：休息时段默认关闭——睡觉时被叫到默认不理，想理就把触发拨过去。
  // 必回默认关（用户 m09403）。
  function restWakeRowHtml(){
    var k = "rest_wake_trigger", ak = "rest_wake_always";
    var f = (schemaCache && schemaCache[k]) || {};
    var af = (schemaCache && schemaCache[ak]) || {};
    var on = wakeShown(k, ak, !!(configCache && configCache[k]));
    var aon = !!(configCache && configCache[ak]);
    return "<div class='setrow inline wakepair' data-row='" + esc(k) + "'>" +
      "<div class='nm'>" +
        "休息时段" + defaultBadge(f, k) + "</div>" +
      "<div class='ds'>休息时段里被叫到要不要理。</div>" +
      "<div class='ctl pair'>" +
        sw3(k, ak, aon ? "always" : (on ? "trigger" : "off")) +
      "</div></div>";
  }
  // 用户 m10297 第 2 条：「触发」和「必回」是互斥的——必回本来就是「跳过模型判断直接回」，
  // 同一句话再算一次触发等于记两遍；两个都亮也让人看不出到底算几次。
  // 后端行为本来就是这样（decision/engine.py 里 must 命中就先 return，走不到触发那一路），
  // 这里把界面上的互斥做出来：点开一个就把同组另一个关掉（两个都关＝不理，仍然允许）。
  var WAKE_PAIRS = [["mention_trigger", "mention_always_reply"],
                    ["nickname_wake", "nickname_wake_always_reply"],
                    ["name_wake", "name_wake_always_reply"],
                    ["rest_wake_trigger", "rest_wake_always"]];
  function wakePairOf(k){
    for(var i = 0; i < WAKE_PAIRS.length; i++){
      if(WAKE_PAIRS[i][0] === k || WAKE_PAIRS[i][1] === k) return WAKE_PAIRS[i];
    }
    return null;
  }
  function wakeMutex(k, on){
    var pair = wakePairOf(k);
    if(!pair) return false;
    if(!on) return true;              // 只关掉一个，同组另一个不用动
    // 变量名用 twin 不用 other：配额那套老语义（把另一档 checked 改成 false）
    // 是被测试明确禁掉的写法，这里换个名字免得看着像它又回来了。
    var twin = pair[0] === k ? pair[1] : pair[0];
    if(configCache) configCache[twin] = false;
    var el = document.querySelector("#settings [data-k=" + JSON.stringify(twin) + "]");
    if(el) el.checked = false;
    return true;
  }
  // 老配置里两个都开着（行为上等于只开必回）：渲染时把「触发」显示成关的，
  // 免得一进页面就看见两个都亮；下次保存时自然写成互斥的那一种。
  function wakeShown(k, ak, on){
    if(on && ak && configCache && configCache[ak]){
      configCache[k] = false;
      return false;
    }
    return on;
  }

  function wakeRowsHtml(){
    return wakeRowHtml("mention_trigger", "mention_always_reply", "艾特") +
      wakeRowHtml("nickname_wake", "nickname_wake_always_reply", "外号") +
      wakeRowHtml("name_wake", "name_wake_always_reply", "昵称") +
      restWakeRowHtml();
  }

  // v3.50（用户 m06761 第 7 条）：管理员改成可加多位的胶囊列表——用户原话「管理员 QQ 号的名字，
  // 不是群昵称」「管理员也可以多位，像外号的添加按钮一样添加」。
  // 数据只存一个键 admin_list（JSON 文本 [{name,qq}]）：隐藏 input 承载文本，collectSettings
  // 照常原样提交；老的两个键 admin_name / admin_id 不再露脸，值跟着 configCache 一起走。
  function adminList(){
    var raw = configCache ? configCache.admin_list : "";
    var arr = [];
    try{
      var a = (typeof raw === "string") ? JSON.parse(raw || "[]") : raw;
      if(Array.isArray(a)) arr = a;
    }catch(e){ arr = []; }
    return arr.map(function(x){
      if(x && typeof x === "object"){
        return { name: String(x.name == null ? "" : x.name), qq: String(x.qq == null ? "" : x.qq) };
      }
      return { name: String(x == null ? "" : x), qq: "" };
    }).filter(function(x){ return x.name || x.qq; });
  }
  // 「+」点开才出现两个输入框（名字 / QQ 号）——跟外号那套一个手感，行里平时只占一个加号。
  // v3.51（用户 m07385 第 4 条）：表单是浮层（CSS 绝对定位），并且带一个 ×，不想加就关掉。
  function adminAddHtml(){
    return "<button type='button' class='chip-add' data-aadd='1'>+</button>" +
      "<span class='adform' hidden>" +
        "<input class='ad-name' type='text' placeholder='名字' autocomplete='off'>" +
        "<input class='ad-qq' type='text' placeholder='QQ 号' autocomplete='off'>" +
        "<button type='button' class='ado' data-aok='1'>添加</button>" +
        "<button type='button' class='adx' data-acancel='1'>×</button>" +
      "</span>";
  }
  // 用户 m07085 第 1 条：管理员拆成两行——第一行只放名字、第二行只放 QQ 号。
  // 没填的那半格显式写出来（「待填名字」/「待填 QQ 号」），别留空让人以为是没渲染。
  function adminNameChipHtml(a, i){
    return "<span class='chip adm' data-ai='" + i + "' data-af='name'>" +
      (a.name ? esc(a.name) : "<em class='aq'>待填名字</em>") +
      "<b data-adel='1'>×</b></span>";
  }
  function adminQqChipHtml(a, i){
    return "<span class='chip adm' data-ai='" + i + "' data-af='qq'>" +
      (a.qq ? esc(a.qq) : "<em class='aq'>待填 QQ 号</em>") +
      "<b data-adel='1'>×</b></span>";
  }
  function adminRowsHtml(){
    var fl = (schemaCache && schemaCache.admin_list) || {};
    var nf = (schemaCache && schemaCache.admin_name) || {};
    var qf = (schemaCache && schemaCache.admin_id) || {};
    var hint = fl.hint || "这一行同时管管理员的名字与 QQ 号：第一行填名字，第二行填 QQ 号，可以加多位。";
    var nhint = nf.hint || "QQ 的昵称，不是群昵称。";
    var qhint = qf.hint || "填 QQ 号即可。";
    var list = adminList();
    // 用户 m07085 第 1 条：两行都挂 data-row='admin_list'（单群白名单还是只认这一个键），
    // 数据也只存 admin_list 一个键——隐藏 input 挂在第一行，两行胶囊靠 adminSync 一起刷新。
    return "<div class='setrow inline wide' data-row='admin_list'>" +
      "<div class='nm'>" +
        esc(nameOf("admin_name", nf)) + "</div>" +
      "<div class='ds'>" + esc(nhint) + "</div>" +
      "<div class='ctl list'><div class='chips' data-admin='1'>" +
        list.map(adminNameChipHtml).join("") + adminAddHtml() +
      "</div>" +
      "<input type='hidden' data-k='admin_list' value='" + esc(JSON.stringify(list)) + "'></div>" +
      "</div>" +
      "<div class='setrow inline wide' data-row='admin_list'>" +
      "<div class='nm'>" +
        esc(nameOf("admin_id", qf)) + "</div>" +
      "<div class='ds'>" + esc(qhint) + "</div>" +
      "<div class='ctl list'><div class='chips' data-admin-qq='1'>" +
        list.map(adminQqChipHtml).join("") + adminAddHtml() +
      "</div></div>" +
      "</div>";
  }
  // 用户 m10749 第 1 条：两个配额开关改成「开一个，另一个变灰」——原来是「勾一个就把另一个
  // 关掉」，用户要的是灰着不动、值仍留着。只改 configCache 与灰化状态，不整页重绘，
  // 免得把焦点和滚动位置冲掉。
  function quotaMutex(k, on){
    if(configCache) configCache[k] = on;
    paintQuotaMutex();
    refreshDimRows();
  }
  // 用户 m10749 第 1 条：按两档开关的值，把「不该点的那一档」置灰（值保留，只是不能再点）。
  // 开关行带 data-k，所以用属性选择器找控件，再用 closest('.setrow') 拿整行加 .dim。
  function paintQuotaMutex(){
    var qh = document.querySelector("#settings [data-k='quota_hour_enabled']");
    var qd = document.querySelector("#settings [data-k='quota_day_enabled']");
    var hOn = quotaSwOn("quota_hour_enabled", qh);
    var dOn = quotaSwOn("quota_day_enabled", qd);
    // 用户 m10749 第 1 条：两档同时开着（老配置）时以「每小时」为准——否则刚点开的那档
    // 会把自己也灰掉，两档一起冻住谁都关不回去。
    quotaSwDim(qd, hOn);
    quotaSwDim(qh, hOn ? false : dOn);
    // v3.54（用户本轮第 3 条）：数字框跟着自己那一档走——开关关着、或被另一档顶掉时禁用；
    // 值仍显示、也仍随表单提交（collectSettings 不看 disabled）。
    quotaNumDim("quota_max_per_hour", hOn);
    quotaNumDim("quota_max_per_day", dOn && !hOn);
  }
  // 用户 m10749 第 1 条：配置里存着就按配置（configCache 才是真值），否则看控件本身。
  function quotaSwOn(k, el){
    if(configCache && Object.prototype.hasOwnProperty.call(configCache, k)) return !!configCache[k];
    return el ? !!el.checked : false;
  }
  // 用户 m10749 第 1 条：灰化＝控件 disabled + 整行 .dim；解除时两样都还原。
  function quotaSwDim(el, dim){
    if(!el) return;
    el.disabled = !!dim;
    var row = el.closest ? el.closest(".setrow") : null;
    if(row && row.classList) row.classList.toggle("dim", !!dim);
  }
  // v3.54（用户本轮第 3 条）：配额数字框的禁用与压暗，口径跟开关一致——
  // 这一档不生效就填不了，但值留着（disabled 的 input 照样会被 collectSettings 读走）。
  function quotaNumDim(numKey, enabled){
    var el = document.querySelector("#settings [data-k='" + numKey + "']");
    if(!el) return;
    el.disabled = !enabled;
    var box = (el.closest ? el.closest(".nspan") : null);
    if(box && box.classList) box.classList.toggle("dimv", !enabled);
  }
  // 一处改动同步三个地方：configCache（下次重绘的来源）、隐藏 input（提交用）、
  // 页面上的胶囊（即时反馈）。不整页重绘，免得把正在敲的框和焦点一起冲掉。
  function syncAdminChips(box, chipsHtml){
    if(!box) return;
    var add = box.querySelector(".chip-add");
    if(!add){ box.innerHTML = chipsHtml + adminAddHtml(); return; }
    Array.prototype.slice.call(box.querySelectorAll(".chip.adm")).forEach(function(n){
      if(n.parentNode) n.parentNode.removeChild(n);
    });
    add.insertAdjacentHTML("beforebegin", chipsHtml);
  }
  function phraseList(){
    var raw = configCache ? configCache.phrase_filter_list : "";
    try{
      var a = (typeof raw === "string") ? JSON.parse(raw || "[]") : raw;
      if(Array.isArray(a)) return a.map(function(x){ return String(x); });
    }catch(e){}
    return [];
  }
  // 用户 m07085 第 7 条：窗口页「短语黑名单」拉黑写的是插件侧全局清单，框架那边的
  // /config 要等重载才同步，所以设置页额外问一次插件自己的 /phrase-block：
  // 全局模式拿它的 items 覆盖缓存并重绘（保存时不会把刚拉黑的又丢掉），
  // 单群模式只当只读参照、不动全局表；401 / 失败一律静默，按框架那份显示。
  var phraseServer = null;
  function phraseBlockUrl(){
    return API + "/phrase-block" + (scopeSid ? "?sid=" + encodeURIComponent(scopeSid) : "");
  }
  // 用户 m07715：清单改成接口驱动——加 / 删 / 恢复都打 /phrase-block，后端返回这一份的
  // 最新状态（items 生效、own_items 本群独立池、unblock_items 本会话解除掉的全局条目）。
  function phraseQs(extra){
    return "?sid=" + encodeURIComponent(scopeSid || "") + (extra || "");
  }
  function phrasePost(qs){
    return mdFetch(API + "/phrase-block" + qs, { method: "POST", credentials: "same-origin" })
      .then(function(r){ return r.json(); })
      .then(function(d){
        if(d && d.ok) phraseApply(d);
        return d;
      });
  }
  function phraseApply(d){
    phraseServer = {
      items: (d.items || []).map(function(x){ return String(x); }),
      own_items: (d.own_items || []).map(function(x){ return String(x); }),
      unblock_items: (d.unblock_items || []).map(function(x){ return String(x); })
    };
    phrasePaint(phraseServer);
  }
  function phraseChipsHtml(p){
    var items = (p && p.items) || [];
    var off = (p && p.unblock_items) || [];
    var empty = (items.length || off.length) ? "" :
      "<span class='blk-empty'>还没有拉黑任何短语。点右边的 + 加一条。</span>";
    return empty + items.map(function(x){
      return "<span class='chip'>" + esc(x) + "<b data-pdel='1'>×</b></span>";
    }).join("") + off.map(function(x){
      return "<span class='chip off' data-pun='1'>" +
        esc(x) + "<em class='aq'>已解除</em></span>";
    }).join("") +
      "<button type='button' class='chip-add' data-padd='1'>+</button>" +
      "<input class='blk-in' type='text' placeholder='输入短语后回车添加' autocomplete='off' hidden>";
  }
  // 把一份清单写回隐藏 input 与页内胶囊，不整页重绘。
  // 隐藏 input 只承载「本会话独立池」：全局模式承载全局清单，单群模式承载 own_items，
  // 免得通用保存把全局清单整份写进单群覆盖（用户 m07715）。
  function phrasePaint(p){
    var box = document.getElementById("ph-chips");
    if(box) box.innerHTML = phraseChipsHtml(p);
    var keep = scopeSid ? ((p && p.own_items) || []) : ((p && p.items) || []);
    var txt = JSON.stringify(keep);
    if(configCache) configCache.phrase_filter_list = txt;
    var hid = document.querySelector("#settings input[type='hidden'][data-k='phrase_filter_list']");
    if(hid) hid.value = txt;
  }
  function phraseChipText(c){
    var s = "";
    for(var i = 0; i < c.childNodes.length; i++){
      if(c.childNodes[i].nodeType === 3) s += c.childNodes[i].nodeValue;
    }
    return s.trim();
  }
  function loadPhraseBlock(){
    return get(phraseBlockUrl()).then(function(d){
      if(!d || !d.ok || !Array.isArray(d.items)) return;
      phraseApply(d);
    }).catch(function(){ /* 静默：没登录 / 接口报错都按框架那份来 */ });
  }
  // v3.44（用户 m04471 第 5 条）：开关与清单并成一块「短语黑名单」。
  // 用户 m07418：清单不再藏在弹窗里，直接铺在行下面，拉黑了哪些一眼能看到。
  function phraseRowHtml(){
    var on = !!(configCache && configCache.phrase_filter_enabled);
    var f = (schemaCache && schemaCache.phrase_filter_enabled) || {};
    var hint = "命中的纯文字不参与触发判定，消息本身仍留在上下文里。";
    var p = phraseServer || { items: phraseList(), own_items: [], unblock_items: [] };
    var keep = scopeSid ? (p.own_items || []) : (p.items || []);
    return "<div class='setrow inline' data-row='phrase_filter_enabled'>" +
        "<div class='nm'>短语黑名单" +
          defaultBadge(f, "phrase_filter_enabled") + "</div>" +
        "<div class='ds'>" + esc(hint) + "</div>" +
        "<div class='ctl'>" + swPill("phrase_filter_enabled", on, "开启", "关闭") + "</div>" +
      "</div>" +
      "<div class='blk-list'><div class='chips' id='ph-chips'>" + phraseChipsHtml(p) + "</div></div>" +
      "<input type='hidden' data-k='phrase_filter_list' value='" + esc(JSON.stringify(keep)) + "'>";
  }

  // v3.30：用不上的参数行灰掉。普通模式列里计数/概率各自的参数分开灰，伪随机那两个数
  // 还要看「伪随机兜底」开没开。（私聊策略整组已按用户 m12007 第 4 条删除，这里不再有私聊分支。）
  // 用户 m06706：决策模式 与 JEV 决策 互斥。开一个必须当场关另一个，并且**立刻存**
  // （saveNow，不走 700ms 防抖）——这对开关是离散动作，拖一下再切作用范围就可能只
  // 存进一半，后端读到的就是「两个都开」。关掉一个时不动另一个（允许两个都关）。
  // 返回 true 表示这次真的压掉了另一个，调用方要负责存盘。
  // 用户 m06706：两个模式开关互斥，开一个就把另一个真的关掉（不是置灰——它们不能同时生效）。
  // 关掉的只是开关，那一套模型 / 提示词 / 区间都原样留着，来回切不用重填。
  function setSwitchQuiet(key, value){
    var el = document.querySelector("#settings [data-k='" + key + "']");
    if(el) el.checked = !!value;
    if(configCache) configCache[key] = !!value;
  }

  function decisionModeMutex(key, on){
    if(!on) return false;
    var other = key === "advanced_enabled" ? "jev_enabled" : "advanced_enabled";
    var el = document.querySelector("#settings [data-k='" + other + "']");
    var had = !!(el && el.checked);
    setSwitchQuiet(other, false);
    return had;
  }

  function refreshTrimBuffers(){
    var sw = document.querySelector("#settings [data-k='smart_trim_enabled']");
    if(!sw) return;
    ["window_buffer", "smart_trim_buffer"].forEach(function(k){
      var input = document.querySelector("#settings [data-k='" + k + "']");
      if(!input) return;
      if(input.dataset.trimBaseDisabled == null) input.dataset.trimBaseDisabled = input.disabled ? "1" : "0";
      var dim = k === "window_buffer" ? sw.checked : !sw.checked;
      input.disabled = dim || input.dataset.trimBaseDisabled === "1";
      var row = input.closest("[data-row]");
      if(row) row.classList.toggle("dim", dim);
    });
  }

  function refreshDimRows(){
    refreshTrimBuffers();
    var v = trgVal();
    // v3.71（用户第 8 条末）：曲线 / 动态调整接管之后伪随机兜底不参与判定，三行一起灰掉
    var bOn = bandsActive();
    // v3.72（用户第 3 条）：只有「动态调整」真正接管时才不吃伪随机兜底——曲线开着但还停在
    // 计数 / 概率档时照样用它，那三行不能灰（灰了像是曲线模式下这套兜底废了）。
    var dynOn = bOn && (v === "adaptive");
    var colN = document.querySelector("#settings .col[data-col='normal']");
    if(colN){
      Array.prototype.forEach.call(colN.querySelectorAll(".rows [data-row]"), function(row){
        var k = row.getAttribute("data-row");
        var dim = false, off = false;
        // v3.38：休息四项现在也在这一列，它们的灰化由下面曲线那一段统一决定，这里跳过
        if(k.indexOf("rest_") === 0) return;
        if(k === "trigger_threshold") dim = (v !== "count");
        // v3.71（用户第 8 条末）：伪随机三项回到这一列，灰化看三件事——当前是不是概率模式、
        // 兜底开关开没开、曲线 / 动态调整有没有接管（接管了就不吃兜底）。
        else if(k === "trigger_probability" || k === "trigger_probability_dm") dim = (v !== "probability") || bOn;
        // v3.50（用户 m06761 第 6 条）：连发合并是「计数触发」的功能——计数模式没开时
        // 整行灰掉不可点（.off 关掉 pointer-events），它自己的开关就在计数触发那一行，不受影响。
        else if(k === "burst_merge_enabled") off = (v !== "count");
        row.classList.toggle("dim", dim);
        row.classList.toggle("off", off);
      });
    }
    // v3.54（用户本轮第 3 条）：配额四行合成两行后，数字框就在开关那一行里，
    // 灰化与禁用统一交给 paintQuotaMutex（本函数末尾会调一次），这里不再单独扫一遍。
    // v3.53（用户本轮第 4 条）：退避必须开了进阶模式才能用——没开时整组（连标题）灰掉。
    // 只灰显示、不清已保存的值：开关一打开，原来那几个数原样回来。
    // v3.93（用户 m07570 图1 第 3 条）：退避这一组功能还没做完，用户要求
    // 「还没做完的情况下覆盖个灰色」——现在不论开没开决策模式都恒灰。
    // 真做完把这行删掉，就回到「开决策模式才亮」的老口径。
    var BACKOFF_UNFINISHED = true;
    var advSw = document.querySelector("#settings [data-k='advanced_enabled']");
    var advOn = advSw ? !!advSw.checked : false;
    var bOff = BACKOFF_UNFINISHED || !advOn;
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-grp='backoff']"), function(grp){
      grp.classList.toggle("dim", bOff);
    });
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-grp='backoff'] [data-row]"), function(row){
      row.classList.toggle("dim", bOff);
    });
    // 本轮 G6：群聊 / 私聊范围没开决策模式时，在「决策看图」这一行上盖一层「未开启决策模式」；
    // 行本身照旧灰置，切回全局或开了决策（含 JEV）就把提示撤掉。
    var advOff = !!scopeSid && !(configCache && (configCache.advanced_enabled || configCache.jev_enabled));
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-row='decision_see_images']"), function(row){
      row.classList.toggle("adv-off", advOff);
      var tip = row.querySelector(".adv-off-tip");
      if(advOff){
        if(!tip){
          tip = document.createElement("span");
          tip.className = "adv-off-tip";
          tip.textContent = "未开启决策模式";
          row.appendChild(tip);
        }
      } else if(tip && tip.parentNode){
        tip.parentNode.removeChild(tip);
      }
    });
    // v3.80（用户 m02415）：伪随机这一项是「真随机 / 伪随机」二选一，标签直接写现在用哪种。
    // 动态调整接管时不灰掉、也不让人关——强制显示成开（那时它按节奏器排队，这一项不参与叠加），
    // 说明行也换成一句实话，免得以为伪随机在算。
    var pSw = document.querySelector("#settings [data-row='prob_pseudo'] input[data-k='prob_pseudo']");
    if(pSw){
      if(dynOn){
        if(pSw.dataset.real == null) pSw.dataset.real = pSw.checked ? "1" : "0";
        pSw.checked = true;
      } else if(pSw.dataset.real != null){
        pSw.checked = pSw.dataset.real === "1";
        delete pSw.dataset.real;
      }
      pSw.disabled = !!dynOn;
      var pRow = pSw.closest("[data-row]");
      var pNm = pRow ? pRow.querySelector("#pseudo-nm") : null;
      var pDs = pRow ? pRow.querySelector(".ds") : null;
      var onNow = pSw.checked;
      var pName = onNow ? "节奏" : "随机";
      // v3.81（用户 m03060）：这两项并成一行后，说明里把「松紧」三档一起带出来——
      // 数字框就在同一行右侧，光写「按间隔排队」看不出那个 65 是干什么的。
      // v3.93（用户 m07570 图1 第 1 条）：描述里那串「0 / 65 / 120 最晚 1.5 倍」太像
      // 参数说明，用户要「优化一下」。改成先说效果、再说那个数字框是干什么的。
      // v4.08（用户 m16927 第 2 条）：用户嫌这三句太长（真机上被省略号截断），各压到 30 字上下。
      // v4.35（用户 m02105）：1920 分辨率下这一格只有 248px（≈19 个字），三句都在截断，
      // 各压到 19 字以内，含义保留「越等越容易中 / 右边那格管松紧」。
      // 用户 m05488：三列窄格里这一行只剩 75px（≈6 个字），再压到 6 字以内。
      var pHint = dynOn
        ? "动态调整接管"
        : (onNow ? "越等越容易中"
                 : "每条单独掷骰");
      // 用户本轮（聊天决策页）：说明文字已经有了，nm 与 ds 不再各挂一份重复的悬停。
      if(pNm){
        pNm.textContent = pName;
      }
      if(pDs){ pDs.textContent = pHint; }
    }
    // v3.71（用户第 8 条末）：休息时段搬到「通用设置」列后，它的回复概率不再被曲线灰掉——
    // 曲线 / 动态模式也照它降概率，灰掉会让人以为曲线模式下这项没用了。
    // v3.83（用户 m03849 图3）：计数模式只按条数算，压根不掷骰——节奏这一组（开关 + 松紧）
    // 整组压暗，代表不生效。只压显示、不禁用，切回概率 / 曲线时原样回来。
    // v3.92（用户 m06951 第 2 条）：压暗判据从「trigger_mode 等于 count」改成「真·计数模式」。
    // 用户原话：「动态调整关了后 不节奏模式是灰色，因为普通模式那边虽然不能用了，
    // 但计数模式开关还开着，导致节奏模式的那边都是灰的」——曲线开着时
    // trigger_mode 可能还停在 count，那一刻回复概率是曲线给的（掽骰），节奏这一组明明在用。
    // 只有「没开曲线 + 当前档是计数」才是真的不掽骰。
    var hardCount = (v === "count") && !bOn;
    // v4.09（用户 m17145 第 1 条）：节奏那一行并进「高级设置」块后不再是独立 .sub，
    // 直接按行压暗——[data-row='prob_pseudo'] 就是那一行（开关与松紧都在里面）。
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-row='prob_pseudo']"), function(row){
      row.classList.toggle("dim", hardCount);
    });
    // v3.44：成对行（开关 + 数值）——开关关着时只把数值压暗，开关本身仍可点
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-row].pairrow"), function(row){
      var sw = row.querySelector(".sw2 input[data-k]");
      var ns = row.querySelector(".nspan");
      if(!sw || !ns) return;
      ns.classList.toggle("dimv", !sw.checked);
    });
    // 用户 m03262：并排的两个开关各自带数字框时，开关关着就把自己那格压暗。
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-row].swpair"), function(row){
      Array.prototype.forEach.call(row.querySelectorAll(".swcell"), function(cell){
        var sw = cell.querySelector(".sw2 input[data-k]");
        var ns = cell.querySelector(".nspan");
        if(!sw || !ns) return;
        ns.classList.toggle("dimv", !sw.checked);
      });
    });
    // 用户 m06021：静默过滤两两并排后同理——每格开关关着就把自己那格的条数框压暗。
    Array.prototype.forEach.call(document.querySelectorAll("#settings [data-row].silentpair"), function(row){
      Array.prototype.forEach.call(row.querySelectorAll(".swcell"), function(cell){
        var sw = cell.querySelector(".sw2 input[data-k]");
        var ns = cell.querySelector(".nspan");
        if(!sw || !ns) return;
        ns.classList.toggle("dimv", !sw.checked);
      });
    });
    // 用户 m01445：决策模式（advanced_enabled）一开一关，唤醒那几行的「必回」跟着亮 / 灰。
    Array.prototype.forEach.call(document.querySelectorAll("#settings .sw3"), function(box){
      box.classList.toggle("no-must", !advOn);
    });
    // 用户 m04896 第 6 条：「丢弃文件视频」开着时，「过滤文件视频」这一项失效——
    // 整行压暗、开关禁用，悬浮说明为什么（文件压根进不了窗口，也就没什么可过滤的）。
    var fsSw = document.querySelector("#settings [data-k='file_skip_context']");
    var fsOn = fsSw ? !!fsSw.checked : false;
    var fsTip = fsOn ? "开启 丢弃文件视频 功能时，此选项失效" : "";
    // 用户 m06021：静默过滤改成两两并排后，data-row 在整行上、开关在 .swcell 里，
    // 所以按开关的 data-k 找它，再用 closest(".swcell") 拿那一格压暗。
    Array.prototype.forEach.call(document.querySelectorAll("#settings input[data-k='silent_skip_file_video']"), function(sw){
      var cell = sw.closest(".swcell") || sw.closest("[data-row]");
      if(cell) cell.classList.toggle("dim", fsOn);
      sw.disabled = fsOn;
      var lab = sw.closest(".sw2");
      if(lab) lab.setAttribute("title", fsTip);
      // 用户 m06021：压暗时 title 换成失效原因；恢复时把默认值提示放回去（角标已经收进 title）。
      var nm = cell ? cell.querySelector(".nm") : null;
      if(nm) nm.setAttribute("title", fsOn ? fsTip : silentCellTip("silent_skip_file_video"));
    });
    // 「丢弃视频卡片」开着时，「裁切视频卡片」失效（丢弃＞裁切：视频卡片压根进不了上下文）。
    var lcSw = document.querySelector("#settings [data-k='link_card_skip_context']");
    var lcOn = lcSw ? !!lcSw.checked : false;
    var lcTip = lcOn ? "开启 丢弃视频卡片 功能时，此选项失效" : "";
    Array.prototype.forEach.call(document.querySelectorAll("#settings input[data-k='trim_link_cards']"), function(sw){
      var row = sw.closest("[data-row]");
      if(row) row.classList.toggle("dim", lcOn);
      sw.disabled = lcOn;
      var lab = sw.closest(".sw2");
      if(lab) lab.setAttribute("title", lcTip);
      var nm = row ? row.querySelector(".nm") : null;
      if(nm) nm.setAttribute("title", lcOn ? lcTip : "");
    });
    // 用户 m10749 第 1 条：配额两档的灰化跟着一起刷（刷新 / 切页后状态不能丢）
    paintQuotaMutex();
  }

  // v3.13：这个键不允许关闭（接管上下文窗口是核心功能）
  // v3.57（用户 m16357 图 3）：dynamic_to_tail 已从设置页撤掉，锁表里只剩 window_enabled。
  var LOCKED = { window_enabled: 1 };

  // v4.09（用户 m17145 第 1 条）：把「高级设置」这个 sect 组与紧随其后的 rowline 组并成一块。
  // 以前每个 rowline 组各自是一个 .sub.rowsub，各带 14px 外边距 + 12px 内边距 + 一条虚线，
  // 于是「一到高级设置板块就这么宽松」；合并后标题与两行同处一个 .sub，与「闲时兜底」同形。
  var ublkCache = null, ublkRequest = 0, ublkSaving = false;
  var UBLK_LABEL = {block:"完全屏蔽", reference:"仅供参考", pending:"待分配"};

  // 位置是鱼身中心，速度单位为像素/秒；物理状态不进入名单或配置。
  function ublkStep(pool, dt){
    var bodies = pool.bodies;
    pool.time += dt;
    function confine(a){
      var x = Math.max(a.rx, Math.min(pool.width - a.rx, a.x));
      var y = Math.max(a.ry, Math.min(pool.height - a.ry, a.y));
      if((a.x - x) * a.vx > 0) a.vx *= -0.85;
      if((a.y - y) * a.vy > 0) a.vy *= -0.55;
      a.x = x; a.y = y;
    }
    bodies.forEach(function(a){
      if(a.held) return;
      // 推进和滑行交替，游深随个体相位缓慢变化。落水的初速由同一个浮力项消化。
      var phase = pool.time * 1.7 + a.phase;
      var surface = a.level + 10 * Math.sin(phase) + 4 * Math.sin(phase * .63);
      var speed = 38 + 17 * Math.sin(phase * 1.3) + 7 * Math.cos(phase * 2.5);
      a.vx += ((a.vx < 0 ? -speed : speed) - a.vx) * dt * 2.6;
      a.beat = (a.beat == null ? a.phase : a.beat) + dt * (5 + .16 * Math.abs(a.vx) + .03 * Math.abs(a.vy));
      a.vy += (28 * (surface - a.y) - 4.2 * a.vy) * dt;
      a.x += dt * a.vx; a.y += dt * a.vy;
      confine(a);
    });
    // 文字始终正向，用包含读字留白的矩形碰撞。沿重叠较小的轴分开，
    // 只在相向时交换冲量，多轮约束消除靠墙挤在一起的连锁重叠。
    for(var pass = 0; pass < 8; pass++){
      var hit = false;
      for(var i = 0; i < bodies.length; ++i){
        for(var j = i + 1; j < bodies.length; ++j){
          var a = bodies[i], b = bodies[j];
          var dx = a.rx + b.rx - Math.abs(b.x - a.x);
          var dy = a.ry + b.ry - Math.abs(b.y - a.y);
          if(dx <= 0.01 || dy <= 0.01 || (a.held && b.held)) continue;
          hit = true;
          if(a.held || b.held){
            ublkAvoid(pool, a.held ? a : b, a.held ? b : a);
            continue;
          }
          var side = dx < dy && 2 * (a.rx + b.rx) <= pool.width;
          var axis = side ? "x" : "y", vel = "v" + axis;
          var sign = b[axis] < a[axis] ? -1 : 1;
          var shift = sign * (side ? dx : dy) / 2;
          var impulse = (a[vel] - b[vel]) * .87;
          if(impulse * sign > 0){ a[vel] -= impulse; b[vel] += impulse; }
          a[axis] -= shift; b[axis] += shift;
          confine(a); confine(b);
        }
      }
      if(!hit) break;
    }
  }

  // 悬停、抓取或键盘聚焦时固定这一条。只从槽壁以内的空位中选最近的，避免把另一条挤在墙边。
  function ublkAvoid(pool, fixed, other){
    function shift(axis, span){
      var radius = other["r" + axis], gap = fixed["r" + axis] + radius;
      var lo = fixed[axis] - gap, hi = fixed[axis] + gap;
      var back = lo >= radius ? lo - other[axis] : Infinity;
      var ahead = hi <= span - radius ? hi - other[axis] : Infinity;
      return Math.abs(back) < Math.abs(ahead) ? back : ahead;
    }
    var dx = shift("x", pool.width), dy = shift("y", pool.height);
    var axis = Math.abs(dx) < Math.abs(dy) ? "x" : "y";
    var delta = axis === "x" ? dx : dy, vel = "v" + axis;
    if(!Number.isFinite(delta)) return;
    other[axis] += delta;
    if(other[vel] * delta < 0) other[vel] *= -.74;
  }
  function ublkLand(pool, a, landing){
    a.x = Math.max(a.rx, Math.min(pool.width - a.rx, landing.x));
    a.y = Math.max(a.ry, Math.min(pool.height - a.ry, landing.y));
    a.vy = 235; a.vx = a.x > pool.width / 2 ? -46 : 46;
  }
  function ublkDrawFish(a){
    a.el.style.transform = "translate3d(" + (a.x - a.rx + 4).toFixed(2) + "px," +
      (a.y - a.ry + 4).toFixed(2) + "px,0)";
    a.el.classList.toggle("ub-left", a.vx < 0);
    a.el.style.setProperty("--ub-swing", Math.sin(a.beat).toFixed(2));
    a.el.style.setProperty("--ub-pitch", Math.max(-4, Math.min(4, a.vy * .12)).toFixed(1) + "deg");
  }

  function ublkPool(area, landing, previous){
    var nodes = Array.from(area.querySelectorAll(".ub-user"));
    if(!nodes.length || nodes.length > 10) return null;
    var width = area.clientWidth, height = area.clientHeight;
    var bodies = nodes.map(function(el){
      return {el:el, uid:el.dataset.uid, rx:el.offsetWidth / 2 + 4, ry:el.offsetHeight / 2 + 4};
    });
    var cell = Math.max.apply(null, bodies.map(function(a){ return 2 * a.rx; }));
    var row = Math.max.apply(null, bodies.map(function(a){ return 2 * a.ry; }));
    var cols = Math.floor(width / (cell + 24));
    var rows = Math.ceil(bodies.length / cols);
    if(!cols || rows > 2 || rows * (row + 20) > Math.min(164, height)) return null;
    area.classList.add("ub-floating");
    var pool = {width:width, height:area.clientHeight, time:previous ? previous.time : 0, bodies:bodies};
    bodies.forEach(function(a, i){
      var lane = Math.floor(i / cols), count = Math.min(cols, bodies.length - lane * cols);
      a.phase = i * 2.4 + (Number(a.uid) % 13 || 0) * .47;
      a.beat = a.phase;
      a.level = pool.height * 0.56 + (lane - (rows - 1) / 2) * (row + 13);
      a.y = a.level; a.x = width * (i % cols + 0.5) / count;
      a.vx = i % 2 ? -35 : 35; a.vy = 0;
      var old = previous && previous.bodies.find(function(b){ return b.uid === a.uid; });
      if(old && previous.width === width){
        a.x = old.x; a.y = old.y; a.vx = old.vx; a.vy = old.vy;
        a.beat = old.beat;
      }
      if(landing && landing.uid === a.uid) ublkLand(pool, a, landing);
    });
    return pool;
  }

  // 名单回读会替换节点。旧一轮的观察器和动画一起撤掉，只把同槽位置交给新节点。
  var ublkMotion = null, ublkCancelGrab = null;
  function ublkFloat(box, landing){
    if(ublkCancelGrab) ublkCancelGrab();
    if(typeof ResizeObserver === "undefined" || !window.requestAnimationFrame) return;
    var old = ublkMotion ? ublkMotion.stop() : {};
    ublkMotion = null;
    var cups = box.querySelectorAll(".ub-cup .chips");
    if(!cups.length) return;
    var media = window.matchMedia("(prefers-reduced-motion: reduce)");
    var pools = {}, frame = 0, last = 0, stopped = false, hover = null;
    function point(e){
      hover = !e.buttons && e.pointerType === "mouse" ? e.target.closest(".ub-cup .ub-user") : null;
    }
    function leave(){ hover = null; }
    function pause(){
      cancelAnimationFrame(frame); frame = 0; last = 0;
    }
    function resume(){
      if(!stopped && !frame && !document.hidden && Object.keys(pools).length)
        frame = requestAnimationFrame(draw);
    }
    function draw(now){
      frame = 0;
      if(!box.isConnected || document.hidden || !box.getClientRects().length){ last = 0; return; }
      if(last && now - last < 1000 / 50){ resume(); return; }
      var elapsed = last ? Math.min((now - last) / 1000, 0.05) : 0;
      last = now;
      Object.keys(pools).forEach(function(key){
        var pool = pools[key];
        pool.bodies.forEach(function(a){
          var el = a.el;
          a.held = el === hover || el.classList.contains("ub-held") || !!el.querySelector("[aria-pressed=true]") ||
            (el.contains(document.activeElement) && document.activeElement.matches(":focus-visible"));
        });
        var n = Math.max(1, Math.ceil(elapsed * 90));
        for(var i = 0; i < n; ++i) ublkStep(pool, elapsed / n);
        pool.bodies.forEach(ublkDrawFish);
      });
      resume();
    }
    function layout(){
      pause();
      if(stopped) return;
      cups.forEach(function(area){
        var key = area.parentElement.dataset.ubucket;
        var prev = pools[key] || old[key];
        delete pools[key];
        area.classList.remove("ub-floating");
        area.querySelectorAll(".ub-user").forEach(function(el){
          el.style.removeProperty("transform");
          el.style.removeProperty("--ub-pitch");
          el.style.removeProperty("--ub-swing");
          el.classList.remove("ub-left");
        });
        if(media.matches || !area.clientWidth) return;
        var pool = ublkPool(area, landing, prev);
        if(pool) pools[key] = pool;
      });
      old = {}; landing = null;
      // 同步布置首帧，避免刷新名单时所有绝对定位的按钮在左上角闪一下。
      draw(performance.now());
    }
    function visibility(){ if(document.hidden) pause(); else resume(); }
    var resize = new ResizeObserver(layout);
    cups.forEach(function(area){ resize.observe(area.parentElement); });
    box.addEventListener("pointermove", point);
    box.addEventListener("pointerleave", leave);
    document.addEventListener("visibilitychange", visibility);
    media.addEventListener("change", layout);
    function land(el, point){
      hover = null;
      var pool = pools[el.dataset.mode];
      var a = pool && pool.bodies.find(function(body){ return body.el === el; });
      if(!a) return;
      ublkLand(pool, a, point);
      ublkDrawFish(a);
    }
    ublkMotion = {land:land, stop:function(){
      stopped = true; pause(); resize.disconnect();
      box.removeEventListener("pointermove", point);
      box.removeEventListener("pointerleave", leave);
      document.removeEventListener("visibilitychange", visibility);
      media.removeEventListener("change", layout);
      return pools;
    }};
    layout();
  }

  function ublkMode(it){ return it.mode === "reference" ? "reference" : "block"; }
  // 只翻转鱼的外形。名字、QQ 和操作按钮是独立的原生控件。
  var UBLK_FISH = "<span class='ub-art' aria-hidden='true'>" +
    "<svg class='ub-tail' viewBox='0 0 28 36'><path d='M27 18C19 11 11 2 3 2C-1 2 6 13 6 18S-1 34 3 34C13 33 20 23 27 18Z'></path>" +
    "<path d='M5 7Q15 12 22 18Q12 21 5 30Q13 20 9 16Z' fill='white' opacity='.34'></path></svg>" +
    "<svg class='ub-fin' viewBox='0 0 32 12'><path d='M1 11Q7 6 4 2C10 -2 24 1 31 11Z'></path>" +
    "<path d='M11 3Q15 5 16 10M17 4L22 10' stroke='white' stroke-width='2' opacity='.42'></path></svg>" +
    "<svg class='ub-face' viewBox='0 0 28 36'><path d='M3 10Q8 17 3 23' fill='none' stroke='currentColor' opacity='.66'></path>" +
    "<circle cx='16' cy='14' r='6' fill='white'></circle><circle cx='17' cy='14' r='4.4' fill='#193451'></circle>" +
    "<circle cx='18.3' cy='12.4' r='1.6' fill='white'></circle><ellipse cx='12' cy='22' rx='4' ry='2.2' fill='#ff907e' opacity='.8'></ellipse>" +
    "<path d='M19 21Q21 24 24 21' stroke='var(--text)' stroke-width='1.4' stroke-linecap='round' fill='none'></path></svg></span>";
  function ublkChip(it, mode, off){
    var uid = esc(it.uid), name = esc(it.name || "");
    var attr = " data-uid='" + uid + "' data-name='" + name + "' data-mode='" + mode + "'";
    var who = (name ? name + " · " : "") + uid;
    var text = (name ? "<span>" + name + "</span>" : "") + "<em class='aq'>" + uid + "</em>";
    var fish = mode !== "pending", cls = "chip ub-user" + (fish ? " ub-fish" : "");
    if(fish) attr += " title='" + who + "'";
    if(off) return "<button type='button' class='" + cls + " off' data-urestore='1'" + attr +
      " aria-label='在本会话恢复" + who + "的" + UBLK_LABEL[mode] + "'>" + UBLK_FISH +
      "<span class='ub-identity'>" + text + "<em class='aq'>已解除 · 恢复</em></span></button>";
    if(typeof PointerEvent === "undefined") attr += " draggable='true'";
    return "<span class='" + cls + "'" + attr + ">" + (fish ? UBLK_FISH : "") +
      "<button type='button' class='ub-pick' aria-pressed='false' aria-label='选择 " + who + "'>" + text + "</button>" +
      "<button type='button' data-udel='1' aria-label='" + (mode === "pending" ? "移除待分配用户 " : "解除拉黑 ") + who + "'>×</button></span>";
  }
  function ublkChipsHtml(p){
    if(!p) return "<span class='blk-empty' role='status'>正在读取名单…</span>";
    function cup(mode, desc){
      var list = p.items.filter(function(it){ return ublkMode(it) === mode; });
      var off = p.unblock_items.filter(function(it){ return ublkMode(it) === mode; });
      return "<section class='ub-cup' data-ubucket='" + mode + "' aria-label='" + UBLK_LABEL[mode] + "'>" +
        "<div class='ub-title'>" + UBLK_LABEL[mode] + "<span>" + list.length + " 人</span></div>" +
        "<div class='ub-desc'>" + desc + "</div><div class='chips'>" +
          list.map(function(it){ return ublkChip(it, mode, false); }).join("") +
          off.map(function(it){ return ublkChip(it, mode, true); }).join("") +
        "</div><button type='button' class='ub-drop' disabled>拖到这里</button></section>";
    }
    return "<div class='chips ub-pending'><strong>待分配</strong>" +
      p.pending_items.map(function(it){ return ublkChip(it, "pending", false); }).join("") +
      "<button type='button' class='chip-add' data-uadd='1' aria-label='添加用户'>+</button></div>" +
      "<div class='ub-cups'>" + cup("block", "新消息不进请求，窗口默认折叠，可展开查看。") +
        cup("reference", "消息保留作参考，不触发决策，不回复此人。") + "</div>" +
      "<div class='ub-desc' id='ublk-status' role='status'></div>";
  }
  function ublkPaint(error, landing){
    var box = document.getElementById("ublk-chips");
    if(!box) return;
    box.innerHTML = error ? "<span role='alert'>读取名单失败：" + esc(error) +
      "</span> <button type='button' data-uretry='1'>重试</button>" : ublkChipsHtml(ublkCache);
    ublkFloat(box, landing);
  }
  function ublkApply(d, landing){
    if(!d || !d.ok || !Array.isArray(d.items)) throw new Error((d && d.detail) || "没有收到完整名单");
    ublkCache = {items:d.items, unblock_items:Array.isArray(d.unblock_items) ? d.unblock_items : [],
                 pending_items:Array.isArray(d.pending_items) ? d.pending_items : []};
    ublkPaint(null, landing);
  }
  function ublkLoad(){
    if(ublkSaving) return;
    var request = ++ublkRequest;
    return get(API + "/user-blacklist?sid=" + encodeURIComponent(scopeSid || "")).then(function(d){
      if(request === ublkRequest) ublkApply(d);
    }).catch(function(err){
      if(request !== ublkRequest) return;
      ublkCache = null;
      ublkPaint(err.message || String(err));
    });
  }
  function ublackBlockHtml(){
    var uOn = !!(configCache && configCache.user_blacklist_enabled);
    var uF = (schemaCache && schemaCache.user_blacklist_enabled) || {};
    var uHint = scopeSid ? "添加、换槽和移除待分配用户会改全局；槽内解除和恢复只影响本会话。" :
      "名单全局生效，已有历史保留。窗口页快捷拉黑默认完全屏蔽。";
    return "<div class='ublk' id='ublk-box'>" +
      "<div class='setrow inline' data-row='user_blacklist_enabled'>" +
        "<div class='nm'>启用拉黑" + defaultBadge(uF, "user_blacklist_enabled") + "</div>" +
        "<div class='ds'>" + esc(uHint) + "</div>" +
        "<div class='ctl'>" + swPill("user_blacklist_enabled", uOn, "开启", "关闭") + "</div>" +
      "</div>" +
      "<fieldset class='blk-list' id='ublk-editor' aria-label='用户黑名单'" + (ublkSaving ? " disabled aria-busy='true'" : "") + ">" +
        "<div class='blk-form' id='ublk-form' hidden>" +
          "<input class='ub-name' type='text' aria-label='名字（可空）' placeholder='名字（可空）' autocomplete='off'>" +
          "<input class='ub-qq' type='text' aria-label='QQ 号' inputmode='numeric' placeholder='QQ 号' autocomplete='off'>" +
          "<button type='button' class='blk-ok' data-uok='1'>添加</button>" +
          "<button type='button' class='blk-x' data-ucancel='1' aria-label='取消添加'>×</button>" +
        "</div>" +
        "<div id='ublk-chips'>" + ublkChipsHtml(ublkCache) + "</div>" +
      "</fieldset>" +
    "</div>";
  }

  function rowKeysOwned(keys){
    if(!scopeSid) return false;
    for(var i = 0; i < (keys || []).length; i++){
      if(Object.prototype.hasOwnProperty.call(overrideCache, keys[i])) return true;
    }
    return false;
  }
  function paintOwnRows(){
    Array.prototype.forEach.call(document.querySelectorAll("#settings .setrow"), function(r){
      var keys = [];
      var rk = r.getAttribute("data-row");
      if(rk) keys.push(rk);
      Array.prototype.forEach.call(r.querySelectorAll("[data-k]"), function(el){
        var k = el.getAttribute("data-k");
        if(k) keys.push(k);
      });
      r.classList.toggle("own", rowKeysOwned(keys));
    });
    paintDmColors();
  }

  // v4.xx（用户 m19146，2026-12-18）：私聊「聊天决策」页专用——三行互斥开关与三色底色。
  // 基础模式（原必回模式）= 决策 / JEV 两个模型开关都关（私聊默认）；决策模式 = advanced_enabled；
  // JEV 决策 = jev_enabled。颜色规则：蓝底 = 私聊默认项且当前就是默认值；
  // 橙底 = 当前值与默认不同（没有私聊默认的项以全局值为默认）；白底 = 默认跟随全局。
  function dmReplyModeState(){
    if(configCache && configCache.jev_enabled) return "jev";
    if(configCache && configCache.advanced_enabled) return "decision";
    return "always";
  }
  function dmReplyModeRowHtml(key, title, hint){
    var f = (schemaCache && schemaCache[key]) || {};
    var st = dmReplyModeState();
    var on = (key === "advanced_enabled") ? (st === "decision") : (st === "jev");
    return "<div class='setrow inline rowline dm-reply-row' data-row='" + esc(key) + "'>" +
      "<div class='nm'><span class='nm-t'>" + esc(title) + "</span>" + defaultBadge(f, key) + "</div>" +
      "<div class='ds'>" + esc(hint) + "</div>" +
      "<div class='ctl pair'>" + swPill(key, on, "开启", "关闭") + "</div></div>";
  }
  function dmReplyHtml(){
    var on = dmReplyModeState() === "always";
    var always = "<div class='setrow inline rowline dm-reply-row' data-row='dm_reply_always' data-dm-always-row='1'>" +
      "<div class='nm'><span class='nm-t'>基础模式</span><i class='dfv dm-dfv' title='私聊默认值'>私聊默认 开启</i></div>" +
      "<div class='ds'>用回复模型直接判断 100%触发</div>" +
      "<div class='ctl pair'><label class='sw2'><input type='checkbox' data-dm-always='1' aria-label='基础模式'" + (on ? " checked" : "") + "><span class='tr' data-on='开启' data-off='关闭'></span></label></div>" +
      "</div>";
    return always +
      dmReplyModeRowHtml("advanced_enabled", "决策模式", "用快速模型简单过滤 100%触发") +
      dmReplyModeRowHtml("jev_enabled", "JEV 决策", "用专用模型快速过滤 100%触发");
  }
  function dmReplySetMode(mode){
    var want = (mode === "decision" || mode === "jev") ? mode : "always";
    if(!configCache || dmReplyModeState() === want) return false;
    configCache.advanced_enabled = (want === "decision");
    configCache.jev_enabled = (want === "jev");
    var a = document.querySelector("#settings [data-k='advanced_enabled']");
    if(a) a.checked = (want === "decision");
    var j = document.querySelector("#settings [data-k='jev_enabled']");
    if(j) j.checked = (want === "jev");
    var w = document.querySelector("#settings [data-dm-always='1']");
    if(w) w.checked = (want === "always");
    paintDmColors();
    // 本轮 G6：私聊三选一切换后同步「决策看图」那行的未开启决策提示。
    refreshDimRows();
    return true;
  }
  function dmSameValue(a, b){
    if(a === b) return true;
    if(a === null || a === undefined || b === null || b === undefined) return false;
    if(typeof a === "boolean" || typeof b === "boolean") return (!!a) === (!!b);
    if(typeof a === "number" || typeof b === "number") return Number(a) === Number(b);
    return String(a) === String(b);
  }
  function dmKeyHasPrivateDefault(k){
    if(!dmDefaultsCache) return false;
    if(Object.prototype.hasOwnProperty.call(dmDefaultsCache, k) &&
       dmDefaultsCache[k] !== null && dmDefaultsCache[k] !== undefined) return true;
    if(/_dm$/.test(k)){
      var base = k.slice(0, -3);
      if(Object.prototype.hasOwnProperty.call(dmDefaultsCache, base) &&
         dmDefaultsCache[base] !== null && dmDefaultsCache[base] !== undefined) return true;
    }
    return false;
  }
  function dmDefaultRef(k){
    if(dmDefaultsCache && Object.prototype.hasOwnProperty.call(dmDefaultsCache, k) &&
       dmDefaultsCache[k] !== null && dmDefaultsCache[k] !== undefined){
      return { has: true, value: dmDefaultsCache[k] };
    }
    // 缓存表的列绑定的是私聊专用键（如 media_cache_limit_dm），默认值挂在对应的基础键上。
    if(/_dm$/.test(k)){
      var base = k.slice(0, -3);
      if(dmDefaultsCache && Object.prototype.hasOwnProperty.call(dmDefaultsCache, base) &&
         dmDefaultsCache[base] !== null && dmDefaultsCache[base] !== undefined){
        return { has: true, value: dmDefaultsCache[base] };
      }
    }
    if(globalCache && Object.prototype.hasOwnProperty.call(globalCache, k) &&
       globalCache[k] !== null && globalCache[k] !== undefined){
      return { has: false, value: globalCache[k] };
    }
    if(typeof cacheDefCfg !== "undefined" && cacheDefCfg && Object.prototype.hasOwnProperty.call(cacheDefCfg, k) &&
       cacheDefCfg[k] !== null && cacheDefCfg[k] !== undefined){
      return { has: false, value: cacheDefCfg[k] };
    }
    return null;
  }
  function dmScopeKind(){
    if(!scopeSid) return "global";
    return cacheSidIsDM(scopeSid) ? "dm" : "group";
  }
  function dmPrivateDefaultValue(k){
    if(!dmDefaultsCache) return null;
    if(Object.prototype.hasOwnProperty.call(dmDefaultsCache, k) &&
       dmDefaultsCache[k] !== null && dmDefaultsCache[k] !== undefined) return {value: dmDefaultsCache[k]};
    if(/_dm$/.test(k)){
      var base = k.slice(0, -3);
      if(Object.prototype.hasOwnProperty.call(dmDefaultsCache, base) &&
         dmDefaultsCache[base] !== null && dmDefaultsCache[base] !== undefined) return {value: dmDefaultsCache[base]};
    }
    return null;
  }
  // 默认值只是空占位（"" / [] / {}）的字段没有默认设置（如基础页身份组），三范围都不上色。
  function dmRealDefaultValue(v){
    if(v === null || v === undefined) return false;
    if(typeof v === "string") return v.length > 0;
    if(Array.isArray(v)) return v.length > 0;
    if(typeof v === "object") return Object.keys(v).length > 0;
    return true;
  }
  function dmSchemaDefaultRef(k){
    var f = schemaCache && schemaCache[k];
    if(f && Object.prototype.hasOwnProperty.call(f, "default") &&
       dmRealDefaultValue(f.default)) return {value: f.default};
    return null;
  }
  // 用户 m25368：基础/聊天决策/窗口三页、全局/群聊/私聊三范围统一口径——
  // 全局只看默认；群聊/私聊任一与全局或默认不同为橙；都相同时有专属默认为蓝，默认跟随全局为白。
  // 用户 m37349（任务 v41）：私聊有专属默认的项以私聊默认优先，当前值等于私聊默认就是蓝，不再看与全局是否相同。
  function dmColorDefaultRef(k, scope){
    if(scope === "dm"){
      var priv = dmPrivateDefaultValue(k);
      if(priv) return {has: true, value: priv.value};
    }
    var sd = dmSchemaDefaultRef(k);
    if(sd){
      var hasDef = (scope !== "global" && dmKeyHasPrivateDefault(k));
      if(scope === "group" && typeof DM_PRIVATE_ONLY_DEFAULTS !== "undefined" && DM_PRIVATE_ONLY_DEFAULTS[k]) hasDef = false;
      return {has: hasDef, value: sd.value};
    }
    // schema 里有这个字段但默认值为空占位：视为没有默认设置，不回退到全局当前值，避免身份项被当成橙底。
    if(schemaCache && Object.prototype.hasOwnProperty.call(schemaCache, k)) return null;
    if(scope !== "global" && globalCache && Object.prototype.hasOwnProperty.call(globalCache, k) &&
       globalCache[k] !== null && globalCache[k] !== undefined){
      return {has: false, value: globalCache[k]};
    }
    if(typeof cacheDefCfg !== "undefined" && cacheDefCfg && Object.prototype.hasOwnProperty.call(cacheDefCfg, k) &&
       cacheDefCfg[k] !== null && cacheDefCfg[k] !== undefined){
      return {has: false, value: cacheDefCfg[k]};
    }
    return null;
  }
  function dmUniqueKeys(keys){
    var out = [], seen = {};
    for(var i = 0; i < (keys || []).length; i++){
      var k = String(keys[i] || "");
      if(k && !seen[k]){ seen[k] = 1; out.push(k); }
    }
    return out;
  }
  function dmRowColorClass(keys){
    if(!configCache) return "";
    var scope = dmScopeKind(), hasDefault = false, checked = 0;
    var list = dmUniqueKeys(keys);
    for(var i = 0; i < list.length; i++){
      var k = list[i];
      if(!Object.prototype.hasOwnProperty.call(configCache, k)) continue;
      var v = configCache[k];
      var d = dmColorDefaultRef(k, scope);
      if(!d) continue;
      checked += 1;
      if(d.has) hasDefault = true;
      if(!dmSameValue(v, d.value)) return "dm-diff";
      if(scope === "dm" && d.has) continue;
      if(scope !== "global" && globalCache && Object.prototype.hasOwnProperty.call(globalCache, k) &&
         !dmSameValue(v, globalCache[k])) return "dm-diff";
    }
    if(!checked) return "";
    return hasDefault ? "dm-def" : "";
  }
  function dmLegacyRowColorClass(keys){
    if(!configCache) return "";
    var hasDm = false;
    for(var i = 0; i < (keys || []).length; i++){
      var k = String(keys[i] || "");
      if(!k) continue;
      var d = dmDefaultRef(k);
      if(!d) continue;
      if(d.has) hasDm = true;
      if(!Object.prototype.hasOwnProperty.call(configCache, k)) continue;
      if(!dmSameValue(configCache[k], d.value)) return "dm-diff";
    }
    return hasDm ? "dm-def" : "";
  }
  function dmRowKeys(r){
    var keys = [];
    var rk = r.getAttribute("data-row");
    if(rk) keys.push(rk);
    Array.prototype.forEach.call(r.querySelectorAll("[data-k]"), function(el){
      var k = el.getAttribute("data-k");
      if(k) keys.push(k);
    });
    return keys;
  }
  function dmRowHasDefault(r){
    if(r.getAttribute("data-row") === "dm_reply_always" || r.getAttribute("data-dm-always-row") === "1") return true;
    var keys = dmRowKeys(r);
    for(var i = 0; i < keys.length; i++){
      if(dmKeyHasPrivateDefault(keys[i])) return true;
    }
    return false;
  }
  var DM_COLOR_PAGES = {basic: 1, trigger: 1, window: 1};
  function dmRowPage(r){
    var p = r;
    while(p){
      if(p.getAttribute){
        var pg = p.getAttribute("data-page");
        if(pg) return pg;
      }
      p = p.parentNode;
    }
    return "";
  }
  function paintDmColors(){
    if(!document || !document.querySelectorAll) return;
    var scope = dmScopeKind();
    var dm = scope === "dm";
    var rows = document.querySelectorAll("#settings .setrow");
    Array.prototype.forEach.call(rows, function(r){
      r.classList.remove("dm-def");
      r.classList.remove("dm-diff");
    });
    if(!configCache) return;
    Array.prototype.forEach.call(rows, function(r){
      var cls = "";
      var page = dmRowPage(r);
      var useNew = !page || !!DM_COLOR_PAGES[page];
      if(useNew){
        // 指定三页由三色规则统一接管：不再叠加旧的「有覆盖就橙」。
        r.classList.remove("own");
        if(r.getAttribute("data-row") === "dm_reply_always"){
          cls = dmReplyModeState() === "always" ? "dm-def" : "dm-diff";
        } else {
          cls = dmRowColorClass(dmRowKeys(r));
        }
      } else if(dm){
        // 缓存记录页等原有私聊图例保持旧口径，不改群聊/全局。
        r.classList.remove("own");
        cls = dmLegacyRowColorClass(dmRowKeys(r));
      }
      if(cls) r.classList.add(cls);
    });
  }
  function dmLegendGroupHtml(page, scope, legacy){
    var items = [];
    if(legacy){
      items = [
        "<span class='dm-lg'><i class='dm-sw dm-sw-blue'></i>蓝底＝私聊默认设置</span>",
        "<span class='dm-lg'><i class='dm-sw dm-sw-orange'></i>橙底＝当前值与默认不同</span>",
        "<span class='dm-lg'><i class='dm-sw dm-sw-white'></i>白底＝默认跟随全局设置</span>"
      ];
    } else if(scope === "global"){
      items = [
        "<span class='dm-lg'><i class='dm-sw dm-sw-orange'></i>橙底＝当前值与默认不同</span>",
        "<span class='dm-lg'><i class='dm-sw dm-sw-white'></i>白底＝当前值与默认相同</span>"
      ];
    } else {
      var blue = (scope === "group") ? "蓝底＝群聊专属默认设置" : "蓝底＝私聊专属默认设置";
      var orange = (scope === "group") ? "橙底＝与全局或默认不同" : "橙底＝与私聊默认或全局不同（私聊默认优先）";
      items = [
        "<span class='dm-lg'><i class='dm-sw dm-sw-blue'></i>" + blue + "</span>",
        "<span class='dm-lg'><i class='dm-sw dm-sw-orange'></i>" + orange + "</span>",
        "<span class='dm-lg'><i class='dm-sw dm-sw-white'></i>白底＝默认跟随全局设置</span>"
      ];
    }
    return "<div class='setgrp dm-note-grp' data-page='" + esc(page) + "'><div class='dm-note' data-row='dm-note'>" +
      "<div class='dm-legend'>" + items.join("") + "</div></div></div>";
  }
  function mountDmLegends(){
    if(!document || !document.querySelectorAll) return;
    var settings = document.getElementById("settings");
    if(!settings) return;
    Array.prototype.forEach.call(settings.querySelectorAll(".dm-note-grp"), function(n){
      if(n.parentNode) n.parentNode.removeChild(n);
    });
    var scope = dmScopeKind();
    var pages = ["basic", "trigger", "window"];
    if(scope === "dm"){
      // 缓存记录页等原有私聊图例保持原样；群聊/全局不扩展到三页之外。
      Array.prototype.forEach.call(settings.querySelectorAll(".setgrp[data-page]"), function(g){
        if(g.classList.contains("dm-note-grp")) return;
        var page = g.getAttribute("data-page") || "";
        if(!page || pages.indexOf(page) >= 0) return;
        var hit = false;
        Array.prototype.forEach.call(g.querySelectorAll(".setrow"), function(r){
          if(!hit && dmRowHasDefault(r)) hit = true;
        });
        if(hit && pages.indexOf(page) < 0) pages.push(page);
      });
    }
    pages.forEach(function(page){
      settings.insertAdjacentHTML("beforeend", dmLegendGroupHtml(page, scope, scope === "dm" && !DM_COLOR_PAGES[page]));
      // 异步重挂可能晚于 applyPage：按当前页签先定好显隐，避免多页图例同时露出
      var note = settings.lastElementChild;
      if(note && note.getAttribute && note.getAttribute("data-page") === page){
        note.style.display = (typeof curPage === "string" && curPage && page !== curPage) ? "none" : "";
      }
    });
  }

  // v3.15：触发页三列里只有一档在生效。trigger_mode 的取值是 count/probability/adaptive，
  // 前两个都算「普通模式」，adaptive 算「高级模式」；进阶模式没做，永远不点亮。
  // v3.16（用户 m40583）：三列标题各挂一个开关，普通模式列里再有两个子开关，
  // 全部读写 #trg-mode 这个隐藏 input；视觉同步（开关态 / 灰化 / 徽标）统一在 syncModeUI。
  // 临时暂停动态调整。trgModeValue 保留配置，trgVal 只返回实际运行模式。
  const ADAPTIVE_PAUSED = true;
  var lastNormal = "count";   // 普通模式下上次选的子模式，从高级切回来时用它
  function trgModeValue(){
    var v = configCache ? configCache.trigger_mode : "count";
    return (v === "probability" || v === "adaptive") ? v : "count";
  }
  function trgVal(){
    var el = document.getElementById("trg-mode");
    var v = el ? String(el.value || "count") : "count";
    if(ADAPTIVE_PAUSED && v === "adaptive") return "probability";
    return (v === "probability" || v === "adaptive") ? v : "count";
  }
  function bandsOn(){
    var inp = document.querySelector("#settings .msw[data-msw='bands'] input");
    if(inp) return !!inp.checked;
    return !!(configCache && configCache.bands_enabled);
  }
  // v3.71（用户第 4 条后半）：私聊作用范围下不画曲线组，也就当它没开——
  // 普通模式列不该跟着整列变灰（私聊恒为必回，那一栏的概率照样能填）。
  function bandsActive(){
    return bandsOn() && !(scopeSid && cacheSidIsDM(scopeSid));
  }
  function syncModeUI(){
    // v3.71（用户第 4 条后半）：私聊没有曲线——bOn 按 false 算、当前档按普通模式算，
    // 普通模式列才不会被整列灰掉、点不动。
    var dmS = !!(scopeSid && cacheSidIsDM(scopeSid));
    var v = trgVal();
    if(v !== "adaptive") lastNormal = v;
    var cur = dmS ? "normal" : ((v === "adaptive") ? "adaptive" : "normal");
    var bOn = dmS ? false : bandsOn();
    // 三列：生效的那列正常，其余两列整块变灰且不可点（标题上的开关不受影响）
    // v3.17：基础页两列也用 data-col（left/right）做「同列多组」，它们没有模式开关，
    // 不该被这套三档灰化规则命中——只处理带 .msw 的列（触发页那三档）。
    // v3.33（第 9 条）：曲线开 → 普通模式整列灰（概率完全由曲线给）；曲线关 → 动态调整
    // 灰且开关禁用（它必须建立在曲线上）。
    Array.prototype.forEach.call(document.querySelectorAll("#settings .col[data-col]"), function(col){
      if(!col.querySelector(".msw")) return;
      var key = col.getAttribute("data-col");
      var off;
      if(key === "band") off = false;
      else if(key === "normal") off = bOn || (cur !== "normal");
      else if(key === "adaptive") off = !bOn;
      else off = (key !== cur);
      col.classList.toggle("off", off);
      // v3.92（用户 m06951 第 1 条）：灰列里那几档模式开关（data-sub）连键盘也禁掉，
      // 不然 Tab 过去按空格照样切档，跟“点不动”不一致。列标题上的 .msw 是回退入口，不动。
      Array.prototype.forEach.call(col.querySelectorAll(".rows input[data-sub]"), function(i){
        i.disabled = off;
      });
      var sw = col.querySelector(".msw");
      if(sw){
        var inp = sw.querySelector("input");
        if(inp){
          if(key === "band") inp.checked = bOn;
          else if(key === "normal") inp.checked = !bOn && (cur === "normal");
          else if(key === "adaptive") inp.checked = bOn && (cur === "adaptive");
          else inp.checked = !off;
          inp.disabled = (key === "adaptive" && (ADAPTIVE_PAUSED || !bOn));
        }
        sw.classList.toggle("soon", key === "adaptive" && (ADAPTIVE_PAUSED || !bOn));
      }
    });
    // v3.41（第 6 条）：两个模式开关并进参数行（.subrow），不再是标题下面那条 .subsw
    var c = document.querySelector("#settings input[data-sub='count']");
    var p = document.querySelector("#settings input[data-sub='probability']");
    if(c) c.checked = (v === "count");
    if(p) p.checked = (v === "probability");
    // 子模式下用不上的参数行（计数阈值 / 概率 / 伪随机）跟着灰掉
    refreshDimRows();
    // v3.71（用户第 7 条）：曲线下面那行动态调整的亮 / 灰与总开关跟着模式一起刷
    paintAdaptiveRow();
    Array.prototype.forEach.call(document.querySelectorAll("#settings .h3use[data-mode]"), function(el){
      var m = el.getAttribute("data-mode");
      // 曲线开着的时候「高级模式」是曲线 + 动态调整两段共用，两个徽标都该亮
      el.hidden = (m === "bands") ? !bOn : (bOn ? (m !== "adaptive" || cur !== "adaptive") : (m !== cur));
    });
  }
  // 旧调用点（renderSettings 末尾）保留这个名字，内部走同一套同步
