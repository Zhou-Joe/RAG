/* Text is tab-scoped. File handles stay in this page and are never written to web storage. */
(function (root) {
  'use strict';
  function create(user, input, attachments) {
    const prefix = 'engenie-draft:' + encodeURIComponent(root.APP_BASE || '/') + ':' + user + ':';
    const filesBySlot = new Map();
    const textBySlot = new Map();
    let slot = '';
    function saveText() {
      if (!slot) return;
      if (input.value) textBySlot.set(slot, input.value);
      else textBySlot.delete(slot);
      try {
        if (input.value) sessionStorage.setItem(prefix + slot, input.value);
        else sessionStorage.removeItem(prefix + slot);
      } catch (_) { /* Retain the in-memory draft if storage is full or disabled. */ }
    }
    input.addEventListener('input', saveText);
    function remove(key) {
      filesBySlot.delete(key);
      textBySlot.delete(key);
      try { sessionStorage.removeItem(prefix + key); } catch (_) {}
      if (slot === key) slot = '';
    }
    function select(key, carry = false) {
      if (key === slot) return;
      if (carry) {
        remove(slot);
        slot = key;
        saveText();
        return;
      }
      if (slot) {
        saveText();
        const files = attachments.items().map(entry => entry.file);
        if (files.length) filesBySlot.set(slot, files);
        else filesBySlot.delete(slot);
      }
      slot = key;
      attachments.clear();
      attachments.add(filesBySlot.get(key) || []);
      filesBySlot.delete(key);
      let text = textBySlot.get(key);
      try {
        text ??= sessionStorage.getItem(prefix + key);
        // Move older single-composer drafts only into their last known conversation.
        const previousThread = sessionStorage.getItem('rag-ask-' + user);
        const legacyKey = 'rag-assistant-draft-' + user;
        if (key === (previousThread ? 'thread/' + previousThread : 'new//')) {
          text ??= sessionStorage.getItem(legacyKey);
          sessionStorage.removeItem(legacyKey);
        }
      } catch (_) {}
      input.value = text || '';
      input.dispatchEvent(new Event('input'));
    }
    function clear() {
      slot = '';
      filesBySlot.clear();
      textBySlot.clear();
      try {
        sessionStorage.removeItem('rag-assistant-draft-' + user);
        for (const name of Object.keys(sessionStorage)) {
          if (name.startsWith(prefix)) sessionStorage.removeItem(name);
        }
      } catch (_) {}
      attachments.clear();
      input.value = '';
    }
    return {select, remove, clear};
  }
  root.FosChatDrafts = {create};
})(globalThis);
