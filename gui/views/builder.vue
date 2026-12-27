<script setup>
import { ref, inject, onBeforeUnmount, onMounted } from "vue";
import { toast } from "bulma-toast";

const $api = inject("$api");

const envs = ref();
let isLeft = false;

// The server may only be starting: without an answer the page asks again every five seconds, and says so once
async function readEnvironments(isAgain = false) {
  if (isLeft) return;
  try {
    const res = await $api.get("/api/v2/plugins/builder/environment");
    envs.value = res.data;
  } catch (error) {
    console.error(error);
    setTimeout(() => readEnvironments(true), 5000);
    if (isAgain) return;
    toast({
      message: document.createTextNode(`The list of environments could not be read. ${error.response?.data?.error || ""}`),
      type: "is-danger",
      position: "bottom-right",
      dismissible: true,
      pauseOnHover: true,
      duration: 5000,
    });
  }
}

onMounted(() => readEnvironments());
onBeforeUnmount(() => { isLeft = true; });
</script>

<template lang="pug">
.content    
  h2 Builder
  p Dynamically compile ability code via docker containers.

.content
<!-- a table with a list of envs -->
  .table-container
    table.table.is-fullwidth
      thead
        tr
          th Name
          th Docker image
          th File extension
          th Working directory
          th Build command
      tbody
        tr(v-for="(env, name) in envs" :key="name")
          td {{ name }}
          td {{ env.docker }}
          td {{ env.extension }}
          td {{ env.workdir }}
          td {{ env.build_command }}
.is-flex.is-align-items-center.is-justify-content-center
    a.button.is-primary(href="/docs/Dynamically-Compiled-Payloads.html" target="_blank")
        span Read more about using Builder to create dynamically-compiled payloads here:
        span.icon
            font-awesome-icon(icon="fas fa-angle-right")

</template>

<style scoped>
/* A name can be long, without a space */
td {
  max-width: var(--size-col);
  overflow-wrap: break-word;
}
/* The command takes the room that the others leave */
td:last-child {
  max-width: none;
  min-width: var(--size-field);
  overflow-wrap: anywhere;
}
</style>
