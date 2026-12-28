// This small host and the MCP connection live as long as the Codex tab.
// Each replacement view has its own timers, DOM listeners and subscriptions.
(() => {
  const transport = window.__CHENGMEN_MCP_BRIDGE__;
  let current;
  let mounting;
  function createScope(resume) {
    const cleanups = [];
    const timers = new Set();
    const abort = new AbortController();
    const bridge = { ...transport };
    for (const key of ['onToolResult', 'onToolInput', 'onHostContextChanged', 'onToolCancelled']) {
      bridge[key] = callback => {
        let replay = true;
        const off = transport[key](value => {
          if (resume && replay && (key === 'onToolInput' || key === 'onToolResult')) return;
          callback(value);
        });
        replay = false;
        if (typeof off === 'function') cleanups.push(off);
        return off;
      };
    }
    const observer = Base => Base && class extends Base {
      constructor(...args) {
        super(...args);
        cleanups.push(() => this.disconnect());
      }
    };
    return {
      resume, bridge,
      listen(target, type, listener, options) {
        const opts = typeof options === 'boolean' ? {capture:options} : options;
        target.addEventListener(type, listener, {...opts, signal:abort.signal});
      },
      ResizeObserver: observer(window.ResizeObserver),
      IntersectionObserver: observer(window.IntersectionObserver),
      requestAnimationFrame(fn) {
        return window.requestAnimationFrame(t => { if (!abort.signal.aborted) fn(t); });
      },
      setTimeout(fn, ms, ...args) {
        if (abort.signal.aborted) return;
        const id = window.setTimeout(() => {
          timers.delete(id);
          if (!abort.signal.aborted) fn(...args);
        }, ms);
        timers.add(id);
        return id;
      },
      setInterval(fn, ms, ...args) {
        if (abort.signal.aborted) return;
        const id = window.setInterval(fn, ms, ...args);
        timers.add(id);
        return id;
      },
      dispose() {
        abort.abort();
        timers.forEach(id => window.clearTimeout(id));
        for (const cleanup of cleanups) cleanup();
        this.disposeView?.();
      }
    };
  }

  window.__cmPanel = {
    get resume() { return mounting?.resume; },
    mount(start) {
      const next = createScope(mounting?.resume);
      try {
        start(next);
      } catch (error) {
        next.dispose();
        throw error;
      }
      current = next;
    },
    async refresh(snapshot, decode, expected) {
      // Only accept the installed local worker's packaged view. No URL, path
      // or executable content is taken from tool input or a collaboration room.
      const source = await transport.callTool('app_updater', {action:'panel_refresh'}, 10);
      if (!source?.html_gz) throw new Error('未收到新版界面');
      if (expected && source.version !== expected) throw new Error('安装版本已变化，请重新检查更新');
      const html = await decode(source.html_gz);
      const parsed = new DOMParser().parseFromString(html, 'text/html');
      const entry = parsed.querySelector('script#chengmen-view');
      const style = parsed.querySelector('style');
      if (!entry || !style || !parsed.querySelector('#viewer') ||
          !entry.textContent.includes('const VIEWER_UI_VERSION = ' + JSON.stringify(source.version) + ';')) {
        throw new Error('新版界面校验失败');
      }
      const resume = snapshot();
      const previous = current;
      const oldBody = document.body;
      const oldStyle = document.querySelector('style');
      const script = document.createElement('script');
      script.textContent = entry.textContent;
      parsed.querySelectorAll('script').forEach(el => el.remove());
      const body = parsed.body;
      body.className = oldBody.className;
      mounting = {resume};
      try {
        oldStyle.replaceWith(style);
        oldBody.replaceWith(body);
        body.appendChild(script);
        if (current === previous) throw new Error('新版界面启动失败，已保留当前页面');
      } catch (error) {
        style.replaceWith(oldStyle);
        body.replaceWith(oldBody);
        throw error;
      } finally {
        mounting = null;
      }
      previous.dispose();
    }
  };
})();
