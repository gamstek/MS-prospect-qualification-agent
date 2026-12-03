(() => {
  "use strict";

  const reportLabel = "阅读详细报告正文";
  const stepSelector = '[data-step-type="user_message"], [data-step-type="assistant_message"], [id^="step-运行过程"]';
  const threadIdPattern = /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/iu;
  const historyLabels = new Map();
  let loadingHistoryLabels = false;
  let historyRenameOpen = false;
  let previousPage = location.pathname;
  let bookmark;
  let frame;

  function chatScrollContainer() {
    return document.querySelector("#welcome-screen, " + stepSelector)
      ?.closest(".flex-grow.overflow-y-auto");
  }

  function addHeader() {
    const header = document.querySelector("#header");
    if (!header) return;
    header.querySelector("#new-chat-button")?.setAttribute("aria-label", "新聊天");
    header.querySelector("#sidebar-trigger-button")?.setAttribute("aria-label", "打开会话历史");
    header.querySelector("#chat-profiles")?.setAttribute("aria-label", "运行模式");
    if (header.querySelector("#research-title")) return;
    const title = document.createElement("span");
    title.id = "research-title";
    title.textContent = "材料领域潜在客户评估";
    const controls = header.querySelector("#chat-profiles")?.parentElement;
    if (controls) controls.before(title);
    else header.firstElementChild.append(title);
  }

  function markHistory() {
    const pageChanged = previousPage !== location.pathname;
    previousPage = location.pathname;
    const visibleThreads = new Set();
    const renameOpen = Boolean(document.querySelector('[role="dialog"] #name'));
    const renameFinished = historyRenameOpen && !renameOpen;
    historyRenameOpen = renameOpen;

    for (const panel of document.querySelectorAll('[data-sidebar="sidebar"]')) {
      const controls = panel.querySelector('[data-sidebar="header"] > :first-child');
      const toggle = controls?.querySelector("#sidebar-trigger-button");
      const search = controls?.querySelector("#search-chats-button");
      const newChat = controls?.querySelector("#new-chat-button");
      if (!toggle || !search || !newChat) continue;

      if (pageChanged && panel.dataset.mobile === "true" && panel.dataset.state === "open") {
        toggle.click();
        continue;
      }

      panel.classList.add("research-history");
      controls.classList.add("research-history-controls");
      search.parentElement.classList.add("research-history-actions");
      newChat.parentElement.classList.add("research-history-new-wrap");
      toggle.setAttribute("aria-label", "关闭会话历史");
      search.setAttribute("aria-label", "搜索会话");
      newChat.setAttribute("aria-label", "新聊天");

      if (!controls.querySelector(".research-history-title")) {
        const title = document.createElement("h2");
        title.className = "research-history-title";
        title.textContent = "会话历史";
        controls.prepend(title);
      }
      if (!newChat.querySelector(".research-history-new-label")) {
        const label = document.createElement("span");
        label.className = "research-history-new-label";
        label.textContent = "新聊天";
        newChat.append(label);
      }

      for (const options of panel.querySelectorAll("#thread-options")) {
        options.setAttribute("aria-label", "会话操作");
      }
      for (const link of panel.querySelectorAll("#thread-history a")) {
        const button = link.querySelector('[data-sidebar="menu-button"]');
        if (button?.dataset.active === "true") {
          link.setAttribute("aria-current", "page");
        } else {
          link.removeAttribute("aria-current");
        }
        const threadId = link.closest('[data-sidebar="menu-item"]')?.id.slice("thread-".length);
        const nativeTitle = button?.querySelector(":scope > span > .truncate");
        if (!threadId || !threadIdPattern.test(threadId) || !nativeTitle) continue;

        const nativeName = nativeTitle.textContent.trim();
        let entry = historyLabels.get(threadId);
        if (!entry) {
          entry = { nativeName, revision: 0, needsLoad: true };
          historyLabels.set(threadId, entry);
        } else {
          const nativeNameChanged = entry.nativeName !== nativeName;
          if (nativeNameChanged) {
            // Chainlit updates this text after its rename request succeeds.
            entry.nativeName = nativeName;
            if (entry.label) entry.label = { ...entry.label, title: nativeName };
          }
          if (nativeNameChanged || renameFinished) invalidateHistoryLabel(entry);
        }
        visibleThreads.add(threadId);
        renderHistoryLabel(button, nativeTitle, entry.label);
      }
    }
    loadHistoryLabels(visibleThreads);
  }

  function invalidateHistoryLabel(entry) {
    entry.revision += 1;
    entry.needsLoad = true;
  }

  function renderHistoryLabel(button, nativeTitle, label) {
    let display = nativeTitle.parentElement.querySelector(":scope > .research-history-row-label");
    if (!label) {
      display?.remove();
      nativeTitle.classList.remove("research-history-native-label");
      button.classList.remove("research-history-labeled");
      return;
    }
    if (!display) {
      display = document.createElement("span");
      display.className = "research-history-row-label";
      const title = document.createElement("span");
      title.className = "research-history-row-title";
      const names = document.createElement("span");
      names.className = "research-history-row-names";
      const total = document.createElement("span");
      total.className = "research-history-row-total";
      title.append(names, total);
      const subtitle = document.createElement("span");
      subtitle.className = "research-history-row-subtitle";
      display.append(title, subtitle);
      nativeTitle.after(display);
    }
    nativeTitle.classList.add("research-history-native-label");
    button.classList.add("research-history-labeled");

    const names = display.querySelector(".research-history-row-names");
    const total = display.querySelector(".research-history-row-total");
    const subtitle = display.querySelector(".research-history-row-subtitle");
    const suffix = label.title.match(/（\d+ 个对象）$/u)?.[0] || "";
    const nameText = suffix ? label.title.slice(0, -suffix.length) : label.title;
    if (names.textContent !== nameText) names.textContent = nameText;
    if (total.textContent !== suffix) total.textContent = suffix;
    if (subtitle.textContent !== label.subtitle) subtitle.textContent = label.subtitle;
    if (display.title !== label.title) display.title = label.title;
  }

  async function loadHistoryLabels(visibleThreads) {
    if (loadingHistoryLabels) return;
    const request = [...visibleThreads].filter((id) => historyLabels.get(id).needsLoad).slice(0, 150);
    if (!request.length) return;

    loadingHistoryLabels = true;
    const revisions = new Map();
    for (const id of request) {
      const entry = historyLabels.get(id);
      entry.needsLoad = false;
      revisions.set(id, entry.revision);
    }
    try {
      const response = await fetch("/mca-history/thread-labels", {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_ids: request }),
      });
      if (!response.ok) return;
      const labels = await response.json();
      for (const id of request) {
        const entry = historyLabels.get(id);
        if (entry.revision !== revisions.get(id)) continue;
        const label = labels?.[id];
        entry.label = typeof label?.title === "string" && label.title && typeof label.subtitle === "string"
          ? label : undefined;
      }
    } catch {
      // The native sidebar remains usable when labels are temporarily unavailable.
    } finally {
      loadingHistoryLabels = false;
      scheduleUpdate();
    }
  }

  function markChatControls(scroll) {
    if (!scroll) return;
    scroll.classList.add("research-chat-scroll");
    document.querySelector("#chat-submit")?.setAttribute("aria-label", "发送消息");
    document.querySelector("#stop-button")?.setAttribute("aria-label", "停止评估");
    const jump = scroll.nextElementSibling?.querySelector("button");
    if (jump) {
      jump.setAttribute("aria-label", "回到底部");
      jump.title = "回到底部";
    }
    const welcome = scroll.querySelector("#welcome-screen");
    const welcomeLogo = welcome?.firstElementChild;
    if (welcomeLogo?.tagName === "IMG" || welcomeLogo?.tagName === "SVG") {
      welcomeLogo.classList.add("research-welcome-logo");
      if (!welcome.querySelector(".research-welcome-title")) {
        const title = document.createElement("h1");
        title.className = "research-welcome-title";
        title.textContent = "开始一项客户评估";
        welcomeLogo.after(title);
      }
    }
    for (const link of scroll.querySelectorAll('a[download], a[href="#"]')) {
      const label = link.textContent.trim();
      if (label === reportLabel) link.classList.add("research-report-open");
      if (/^(简洁版评估|详细评估)\.md$/u.test(link.getAttribute("download") || "")) {
        link.classList.add("research-report-download");
      }
    }
  }

  function prepareReader() {
    const reader = document.querySelector("#element-view");
    if (!reader || reader.firstElementChild.lastElementChild?.textContent.trim() !== reportLabel) return;
    reader.classList.add("research-report-reader");
    const back = reader.firstElementChild.querySelector("button");
    if (back && !back.id) {
      back.id = "research-report-back";
      const label = document.createElement("span");
      label.textContent = "返回对话";
      back.append(label);
    }
    const content = reader.querySelector(".page-text");
    if (!content || reader.querySelector("#research-report-toc")) return;
    const headings = [...content.querySelectorAll("h2")];
    if (headings.length < 2) return;

    const toc = document.createElement("nav");
    toc.id = "research-report-toc";
    toc.setAttribute("aria-label", "详细报告目录");
    const title = document.createElement("p");
    title.textContent = "目录";
    const list = document.createElement("ul");
    for (const heading of headings) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = heading.textContent.trim();
      button.addEventListener("click", () => {
        heading.tabIndex = -1;
        heading.focus({ preventScroll: true });
        heading.scrollIntoView({ block: "start" });
      });
      item.append(button);
      list.append(item);
    }
    toc.append(title, list);
    content.before(toc);
  }

  function rememberChat(link) {
    const scroll = chatScrollContainer();
    if (!scroll) return;
    const viewport = scroll.getBoundingClientRect();
    const anchor = [...scroll.querySelectorAll(stepSelector)].find(
      (step) => step.getBoundingClientRect().bottom > viewport.top
    );
    bookmark = {
      path: location.pathname + location.search,
      scrollTop: scroll.scrollTop,
      stepId: anchor?.id || anchor?.querySelector('[id^="step-"]')?.id,
      offset: anchor ? anchor.getBoundingClientRect().top - viewport.top : 0,
      linkStepId: link.closest('[id^="step-"]')?.id
    };
  }

  function restoreChat(scroll) {
    if (!bookmark?.readerOpened || !scroll || location.pathname + location.search !== bookmark.path) return;
    const saved = bookmark;
    const linkStep = saved.linkStepId && document.getElementById(saved.linkStepId);
    if (saved.linkStepId && !scroll.contains(linkStep)) return;
    bookmark = undefined;
    const anchorNode = saved.stepId && document.getElementById(saved.stepId);
    const anchor = anchorNode?.closest(stepSelector);
    const link = linkStep?.querySelector(".research-report-open");
    link?.focus({ preventScroll: true });
    if (anchor && scroll.contains(anchor)) {
      const offset = anchor.getBoundingClientRect().top - scroll.getBoundingClientRect().top;
      scroll.scrollTop += offset - saved.offset;
    } else {
      scroll.scrollTop = saved.scrollTop;
    }
  }

  function update() {
    frame = undefined;
    addHeader();
    markHistory();
    if (location.pathname.startsWith("/element/")) {
      if (bookmark) bookmark.readerOpened = true;
      prepareReader();
    } else {
      const scroll = chatScrollContainer();
      markChatControls(scroll);
      restoreChat(scroll);
    }
  }

  function scheduleUpdate() {
    if (frame === undefined) frame = requestAnimationFrame(update);
  }

  window.addEventListener("message", (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const id = event.data?.threadId;
    if (typeof id !== "string" || !threadIdPattern.test(id)) return;
    if (event.data.type === "mca:thread-title-updated") {
      const entry = historyLabels.get(id);
      if (entry) {
        invalidateHistoryLabel(entry);
        scheduleUpdate();
      }
      return;
    }
    if (event.data.type !== "mca:current-thread" || location.pathname !== "/" ||
        !window.matchMedia("(max-width: 767px)").matches) return;

    // The native history component is unmounted while the mobile drawer is closed.
    // Keep its reload URL without interrupting the active socket or switching pages.
    history.replaceState(history.state, "", "/thread/" + id);
    scheduleUpdate();
  });

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a.element-link");
    if (link?.textContent.trim() === reportLabel && event.button === 0 &&
        !event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey) {
      rememberChat(link);
      // Chainlit opens the reader itself. Skip the anchor's extra hash navigation.
      event.preventDefault();
    }
    if (event.target.closest("#research-report-back") && bookmark) {
      event.preventDefault();
      event.stopPropagation();
      history.back();
    }
  }, true);
  window.addEventListener("popstate", scheduleUpdate);
  new MutationObserver((records) => {
    if (records.some((record) => record.type === "childList" || record.target.parentElement?.closest("#thread-history"))) {
      scheduleUpdate();
    }
  }).observe(document.body, { childList: true, characterData: true, subtree: true });
  scheduleUpdate();
})();
