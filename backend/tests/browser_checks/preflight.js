// Mock data only. Never used by the product or a real evaluation.
(() => {
    window.hostReady = false;
    window.generated = 0;
    const target = { id: 'target-1', remote_model: 'deepseek-flash', base_url: 'https://api.deepseek.com', model_key: '验证模型', model_version: 'v1', default_config_version_id: 'config-1' };
    window.fetch = async (url, init = {}) => {
        const p = String(url);
        let data = [];
        if (/\/(evaluation-tasks|runs)$/.test(p) && init.method === 'POST') {
            window.generated++;
            throw Error('generation forbidden');
        }
        if (p.endsWith('/auth/me'))
            data = {id:'fixture-user',login:'fixture',display_name:'Fixture',provider:'local',role:'regular'};
        else if (p.includes('/system/capabilities'))
            data = { evaluation_enabled: true };
        else if (p.includes('/target-bindings'))
            data = [target];
        else if (p.includes('/ssh-resources'))
            data = [{ id: 'resource-1', binding_key: '验证资源', host: 'fixture.invalid', port: 22 }];
        else if (p.includes('/planning/options'))
            data = {
                compilations: [{ id: 'config-1', target_id: target.id, dataset: 'GPQA', input_ready: true,
                    sha256: 'a'.repeat(64), config: { subcommand: 'llm_accuracy', params: {} } }],
                manifests: [{ id: 'manifest-1', dataset: 'GPQA', scope: 'full', sample_count: 2 }],
                curves: [],
            };
        else if (p.includes('/planning/resources/preflight')) {
            const reasons = window.hostReady ? [] : ['no_supported_datasets'];
            data = { id: 'check-1', state: 'completed', result: {
                execution_ready: window.hostReady, supported_datasets: window.hostReady ? ['GPQA'] : [],
                blocking_reasons: reasons, dataset_checks: [
                    { task_id: 'GPQA', dataset: 'GPQA', blocking_reasons: reasons },
                ],
            } };
        } else if (p.includes('/planning/active-probe')) data = null;
        return new Response(JSON.stringify({ data, next_offset: null }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    };
})();
