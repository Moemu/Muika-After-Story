<script lang="ts">
export type Value = string | number | boolean | string[] | null
export type Field = {
  key: string
  label: string
  kind?: 'number' | 'select' | 'check' | 'list' | 'password'
  choices?: (string | { value: string; label: string })[]
  hint?: string
  min?: number
  max?: number
  step?: number
  required?: boolean
  wide?: boolean
  optionalNumber?: boolean
  readonly?: boolean
}
</script>
<script setup lang="ts">
defineProps<{ fields: Field[]; values: Record<string, Value>; readonly?: boolean }>()
const emit = defineEmits<{ change: [key: string, value: Value] }>()

function setText(field: Field, value: string) {
  emit('change', field.key, field.kind === 'number' ? (value === '' ? null : Number(value)) : value)
}
</script>

<template>
  <div class="fields">
    <div v-for="f in fields" :key="f.key" :class="{ 'field-wide': f.wide }">
      <VSelect
        v-if="f.kind === 'select'"
        :label="f.label"
        :readonly="readonly || f.readonly"
        :items="
          f.choices?.map((choice) =>
            typeof choice === 'string'
              ? { title: choice, value: choice }
              : { title: choice.label, value: choice.value },
          )
        "
        :model-value="values[f.key] as string"
        :hint="f.hint"
        :persistent-hint="!!f.hint"
        @update:model-value="emit('change', f.key, $event)"
      />
      <VSwitch
        v-else-if="f.kind === 'check'"
        :label="f.label"
        :readonly="readonly || f.readonly"
        :model-value="!!values[f.key]"
        :hint="f.hint"
        :persistent-hint="!!f.hint"
        :hide-details="!f.hint"
        @update:model-value="emit('change', f.key, !!$event)"
      />
      <VTextarea
        v-else-if="f.kind === 'list'"
        :label="f.label"
        :readonly="readonly || f.readonly"
        rows="2"
        :model-value="((values[f.key] as string[]) ?? []).join('\n')"
        :hint="f.hint"
        :persistent-hint="!!f.hint"
        @update:model-value="emit('change', f.key, $event.split('\n'))"
      />
      <VTextField
        v-else
        :label="f.label"
        :readonly="readonly || f.readonly"
        :type="f.kind === 'number' ? 'number' : f.kind === 'password' ? 'password' : 'text'"
        :autocomplete="f.kind === 'password' ? 'new-password' : 'off'"
        :model-value="String(values[f.key] ?? '')"
        :required="f.required || (f.kind === 'number' && !f.optionalNumber)"
        :min="f.min"
        :max="f.max"
        :step="f.step ?? 'any'"
        :hint="f.hint"
        :persistent-hint="!!f.hint"
        @update:model-value="setText(f, $event)"
      />
    </div>
  </div>
</template>
