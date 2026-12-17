(async function applyAiRuntimeLabels() {
    try {
        const response = await fetch('/runtime_status');
        if (!response.ok) return;
        const data = await response.json();
        const provider = data.ai_provider || 'Groq';
        const model = data.ai_model || '';
        document.querySelectorAll('[data-ai-runtime-text]').forEach((element) => {
            const template = element.getAttribute('data-ai-runtime-text');
            element.textContent = template
                .replaceAll('{provider}', provider)
                .replaceAll('{model}', model);
        });
        if (data.ai_deployment_mode === 'local') {
            const summaryModel = document.getElementById('summaryModel');
            if (summaryModel) {
                [...summaryModel.options].forEach((option) => {
                    if (option.value.startsWith('groq:')) option.remove();
                });
                const localOption = document.createElement('option');
                localOption.value = `local:${model}`;
                localOption.textContent = `${provider} (${model})`;
                summaryModel.appendChild(localOption);
                summaryModel.options[0].textContent = `Automatic: ${provider} first`;
                summaryModel.value = localOption.value;
            }
        }
    } catch (_) {
        // The existing Groq labels remain the safe default for Groq deployments.
    }
}());
