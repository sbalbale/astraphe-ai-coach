<script lang="ts">
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import ThirdPartyNotices from '$lib/components/ThirdPartyNotices.svelte';
</script>

<svelte:head><title>Open-source licenses · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Open-source licenses" backLabel="About" backHref="/profile/about" />
  <ThirdPartyNotices />
</div>
