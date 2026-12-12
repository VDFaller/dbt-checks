{#
    Fail when an opted-in model sets static_analysis to off and has more than
    `when_downstream_models_exceed` enabled transitive downstream models
    (default 0, so leaf models pass and any downstream model fails).

    dbt's Information Schema stores only the resolved static_analysis value, so
    running dbt with `--static-analysis off` or `DBT_STATIC_ANALYSIS=off` marks
    every unconfigured model as `off`. When invocation-level static analysis is
    off, skip the static_analysis rule so project-wide fallback runs do not
    fail on every model, while still reporting check configuration errors.
#}
{% set ns = namespace(cli_static_analysis=none, expect_value=false) %}
{% if flags is defined and flags.INVOCATION_COMMAND is defined and flags.INVOCATION_COMMAND %}
    {% for token in flags.INVOCATION_COMMAND.split() %}
        {% if ns.expect_value %}
            {% set ns.cli_static_analysis = token | trim | lower %}
            {% set ns.expect_value = false %}
        {% elif token == '--static-analysis' %}
            {% set ns.expect_value = true %}
        {% elif token.startswith('--static-analysis=') %}
            {% set ns.cli_static_analysis = token[18:] | trim | lower %}
        {% endif %}
    {% endfor %}
{% endif %}
{% set effective_invocation_static_analysis = (
    ns.cli_static_analysis
    if ns.cli_static_analysis is not none
    else (env_var('DBT_STATIC_ANALYSIS', '') | trim | lower)
) %}
{% set invocation_static_analysis_off = (effective_invocation_static_analysis == 'off') %}

with recursive configured_models as (
    {{ dbt_checks.configured_models(
        'model_has_static_analysis',
        {'when_downstream_models_exceed': 0}
    ) }}
),

validated_models as (
    select
        configured_models.unique_id,
        configured_models.when_downstream_models_exceed,
        case
            when configured_models.config_error is not null
                then configured_models.config_error
            when configured_models.when_downstream_models_exceed < 0
                then 'when_downstream_models_exceed must be >= 0'
        end as config_error
    from configured_models
),

off_models as (
    select
        validated_models.unique_id,
        validated_models.when_downstream_models_exceed
    from validated_models
    inner join {{ info_schema('models') }} as models
        on models.unique_id = validated_models.unique_id
    where validated_models.config_error is null
        and not {{ 'true' if invocation_static_analysis_off else 'false' }}
        and lower(coalesce(
            json_extract_string(
                json_extract_string(models.config, '$'),
                '$.static_analysis'
            ),
            ''
        )) = 'off'
),

downstream(root_unique_id, descendant_unique_id) as (
    select
        off_models.unique_id as root_unique_id,
        edges.child_unique_id as descendant_unique_id
    from off_models
    inner join {{ info_schema('edges') }} as edges
        on edges.parent_unique_id = off_models.unique_id
    where edges.child_unique_id <> off_models.unique_id

    union

    select
        downstream.root_unique_id,
        edges.child_unique_id as descendant_unique_id
    from downstream
    inner join {{ info_schema('edges') }} as edges
        on edges.parent_unique_id = downstream.descendant_unique_id
    where edges.child_unique_id <> downstream.root_unique_id
),

downstream_model_counts as (
    select
        off_models.unique_id,
        off_models.when_downstream_models_exceed,
        count(distinct downstream_models.unique_id) as downstream_count
    from off_models
    left join downstream
        on downstream.root_unique_id = off_models.unique_id
    left join {{ info_schema('models') }} as downstream_models
        on downstream_models.unique_id = downstream.descendant_unique_id
        and downstream_models.enabled
    group by
        off_models.unique_id,
        off_models.when_downstream_models_exceed
)

select
    unique_id,
    config_error as issue
from validated_models
where config_error is not null

union all

select
    unique_id,
    'static_analysis is off with ' || downstream_count
        || ' downstream model' || case when downstream_count = 1 then '' else 's' end
        || '; required when downstream models exceed '
        || when_downstream_models_exceed as issue
from downstream_model_counts
where downstream_count > when_downstream_models_exceed
