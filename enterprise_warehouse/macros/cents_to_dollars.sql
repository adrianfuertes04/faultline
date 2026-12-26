{% macro cents_to_dollars(cents) -%}
    cast(({{ cents }}) / 100.0 as decimal(20, 2))
{%- endmacro %}
