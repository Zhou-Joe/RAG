/* Shared by the auto task editor and the knowledge base delivery settings. */
(() => {
  'use strict';

  const t = text => window.FOSI18n?.t(text) || text;
  window.DeliveryWorkflows = class {
    constructor(form, signal) {
      this.settings = {};
      this.root = form.querySelector('[data-workflow-controls]');
      this.attachment = form.elements.html_attachments_supported;
      this.fields = ['email', 'teams'].map(kind => ({
        kind,
        select: form.elements[kind + '_workflow_source'],
        url: form.elements[kind + '_workflow_url'],
        override: this.root.querySelector('[data-workflow-override="' + kind + '"]'),
        status: this.root.querySelector('[data-workflow-state="' + kind + '"]'),
        profile: this.root.querySelector('[data-workflow-profile="' + kind + '"]'),
      }));
      for (const {select, url, kind} of this.fields) {
        select.addEventListener('change', () => { this.dirty = true; this.render(); });
        url.addEventListener('input', () => {
          this.dirty = true;
          if (kind === 'email') this.attachment.checked = false;
        });
      }
      this.attachment.addEventListener('change', () => { this.dirty = true; });
      document.addEventListener('fos:languagechange', () => this.render(), {signal});
      // Personal links can be saved, replaced or removed in the profile tab.
      this.sequence = 0;
      let timer;
      const refresh = () => {
        clearTimeout(timer);
        if (!document.hidden) timer = setTimeout(() => this.refresh(signal), 80);
      };
      document.addEventListener('visibilitychange', refresh, {signal});
      window.addEventListener('focus', refresh, {signal});
      signal?.addEventListener('abort', () => clearTimeout(timer), {once:true});
    }

    load(settings = {}, preserveEdits = false) {
      this.settings = settings;
      if (!preserveEdits || !this.dirty) {
        this.dirty = false;
        for (const {kind, select, url} of this.fields) {
          select.value = settings[kind + '_workflow_source'] || 'task';
          url.value = '';
        }
        this.attachment.checked = (settings.task_html_attachments_supported ?? settings.html_attachments_supported) === true;
      }
      this.render();
    }

    render() {
      for (const {kind, select, url, override, status, profile} of this.fields) {
        const custom = select.value === 'task';
        override.hidden = !custom;
        url.disabled = !custom;
        if (kind === 'email') this.attachment.disabled = !custom;
        const stored = this.settings['task_' + kind + '_workflow_saved'] ?? this.settings.saved_workflow_types?.includes(kind);
        status.textContent = t(stored ? '已保存' : '尚未配置');
        for (const option of select.options) {
          if (option.value === 'task') continue;
          const missing = option.dataset.saved !== 'true';
          // A deleted profile must stay selected until its owner chooses a replacement.
          option.disabled = missing && option.value !== this.settings[kind + '_workflow_source'] && !option.selected;
          option.textContent = t(option.dataset.label) + (missing ? ' · ' + t('未设置') : '');
        }
        const option = select.selectedOptions[0];
        if (custom) profile.textContent = '';
        else if (option?.dataset.saved !== 'true') {
          profile.textContent = t('个人工作流已移除，请重新配置或选择任务专用链接。');
        } else {
          profile.textContent = t('发送时使用个人信息中保存的最新链接。') +
            (kind === 'email' ? ' ' + t(option.dataset.attachments === 'true' ? '已映射附件' : '未映射附件') : '');
        }
      }
    }

    read() {
      const result = {};
      for (const {kind, select, url} of this.fields) {
        result[select.name] = select.value;
        if (select.value === 'task') {
          result[url.name] = url.value;
          if (kind === 'email') result.html_attachments_supported = this.attachment.checked;
        }
      }
      return result;
    }

    async refresh(signal) {
      const ticket = ++this.sequence;
      try {
        const response = await fetch(this.root.dataset.profilesUrl, {signal, cache:'no-store', headers:{Accept:'application/json'}});
        if (!response.ok) return;
        const data = await response.json();
        if (signal?.aborted || ticket !== this.sequence) return;
        for (const entry of [data.email_choice, ...data.teams_choices]) {
          const option = this.root.querySelector('option[value="' + entry.target + '"]');
          if (!option) continue;
          option.dataset.saved = String(entry.saved);
          option.dataset.attachments = String(entry.html_attachments_supported);
        }
        this.render();
      } catch {
        // Keep unsaved fields intact. The server revalidates profile references on save.
      }
    }
  };
})();
