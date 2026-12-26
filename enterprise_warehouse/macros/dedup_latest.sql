{% macro dedup_latest(key, updated_at, tie_breaker) -%}
    qualify row_number() over (
        partition by {{ key }} order by {{ updated_at }} desc, {{ tie_breaker }} desc
    ) = 1
{%- endmacro %}
