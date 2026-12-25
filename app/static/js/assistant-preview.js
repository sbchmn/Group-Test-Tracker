// Keep the transcript in this tab's DOM only. The signed form value carries scoped search state.
(() => {
    const panel = document.querySelector('#conversation-panel');
    if (!panel || !window.fetch || !window.FormData) return;
    const editor = document.querySelector('#compose-editor');
    const fields = Array.from(editor.querySelectorAll('textarea'));
    const previous = editor.querySelector('#previous-prompts');
    const status = editor.querySelector('#prompt-status');
    const updateStatus = () => {
        const changed = fields.some(field => field.value !== field.defaultValue);
        status.textContent = changed ? 'Unsaved changes. Run a preview to test this draft.' : '';
    };
    editor.addEventListener('input', updateStatus);
    editor.addEventListener('reset', () => setTimeout(updateStatus, 0));
    editor.querySelectorAll('[data-restore]').forEach(button => {
        button.hidden = false;
        button.addEventListener('click', () => {
            const field = editor.elements.namedItem(button.dataset.restore);
            field.value = field.dataset.default;
            updateStatus();
        });
    });
    if (previous) {
        previous.hidden = false;
        previous.addEventListener('click', () => {
            const saved = JSON.parse(previous.dataset.previous);
            for (const field of fields) {
                const key = field.name === 'guidance' ? 'qa_instructions' : field.name;
                field.value = saved[key] || field.dataset.default || '';
            }
            updateStatus();
        });
    }
    // A fresh conversation should not discard an unsaved prompt experiment.
    const clearConversation = () => {
        panel.querySelector('[name="conversation"]').value = '';
        panel.querySelector('#previous-turns').replaceChildren();
        panel.querySelector('#preview ol')?.remove();
        panel.querySelector('#reply')?.remove();
        panel.querySelector('#preview [type="submit"]').textContent = 'Run preview';
        panel.querySelector('[role="status"]').textContent = '';
        panel.querySelector('#question').value = '';
        panel.querySelector('#question').focus();
    };
    panel.addEventListener('click', event => {
        if (!event.target.closest('#new-conversation')) return;
        event.preventDefault();
        if (panel.getAttribute('aria-busy') !== 'true') clearConversation();
    });
    panel.addEventListener('submit', async event => {
        if (event.target.id !== 'preview' || !event.submitter) return;
        event.preventDefault();
        if (panel.getAttribute('aria-busy') === 'true') return;
        const form = event.target;
        const submit = event.submitter;
        const data = new FormData(form);
        for (const field of fields) data.set(field.name, field.value);
        if (submit.name === 'choice') {
            data.set('choice', submit.value);
            data.set('question', submit.textContent.trim());
        }
        panel.setAttribute('aria-busy', 'true');
        const status = panel.querySelector('[role="status"]');
        status.textContent = 'Waiting for the assistant…';
        const controls = [...panel.querySelectorAll('button, textarea')].filter(el => !el.disabled);
        controls.forEach(el => { el.disabled = true; });
        try {
            const response = await fetch(window.location.href, { method: 'POST', body: data });
            if (response.redirected) {
                if (response.url === form.action) {
                    controls.forEach(el => { el.disabled = false; });
                    clearConversation();
                    status.textContent = 'Preview expired. Start again with your current draft.';
                } else {
                    location.assign(response.url);
                }
                return;
            }
            if (!response.ok) throw new Error();
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const next = page.querySelector('#conversation-panel');
            if (!next || !next.querySelector('#reply')) throw new Error();
            const history = panel.querySelector('#previous-turns');
            const previous = panel.querySelector('#reply');
            if (previous) {
                previous.removeAttribute('id');
                previous.querySelectorAll('button, a, details, pre, h6').forEach(el => el.remove());
                history.append(previous);
            }
            const keep = Number(next.dataset.history);
            while (history.children.length > keep) history.firstElementChild.remove();
            next.querySelector('#previous-turns').replaceWith(history);
            panel.replaceChildren(...next.childNodes);
            page.querySelector('#daily-metrics').open = document.querySelector('#daily-metrics').open;
            document.querySelector('#assistant-usage').replaceWith(page.querySelector('#assistant-usage'));
            panel.querySelector('#reply').scrollIntoView({block:'nearest'});
            panel.querySelector('#question').focus({preventScroll:true});
        } catch {
            status.textContent = 'Preview unavailable. Check assistant settings or start a new conversation.';
            controls.forEach(el => { el.disabled = false; });
        } finally {
            panel.removeAttribute('aria-busy');
        }
    });
})();
