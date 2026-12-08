<script lang="ts">
  /**
   * Shown wherever a free account meets a premium feature. Links to /upgrade, which
   * decides between "Start free trial" and "Request Premium".
   *   feature: 'plan'  training plans (Today, Plan, Readiness…)
   *            'coach' coach chat
   *            'notes' coach notes (debriefs, weekly summary) on Notifications
   *   compact: one quiet line + link, for tight spots (cards, under a composer)
   */
  import EmptyStateCard from './EmptyStateCard.svelte';
  import { navTo } from '$lib/nav';

  let { feature, compact = false }: { feature: 'plan' | 'coach' | 'notes'; compact?: boolean } = $props();

  const COPY = {
    plan: {
      icon: 'calendar-plus',
      title: 'Training plans are a premium feature',
      message:
        'Your coach builds and adjusts a week-by-week plan around your goal and recovery. Upgrade to premium to use it.',
      line: 'Training plans are a premium feature.',
    },
    coach: {
      icon: 'chat',
      title: 'Coach chat is a premium feature',
      message:
        'Your coach answers questions about your workouts, recovery and sleep, and builds your plan. Upgrade to premium to use it.',
      line: 'Coach chat is a premium feature.',
    },
    notes: {
      icon: 'chat',
      title: 'Coach notes are a premium feature',
      message:
        'Your coach writes a short debrief after each synced workout and a summary of your week. Upgrade to premium to get them.',
      line: 'Coach notes are a premium feature.',
    },
  } as const;
  const c = $derived(COPY[feature]);
</script>

{#if compact}
  <p class="m-0 text-[13px] text-text2">
    {c.line}{' '}<a href="/upgrade" class="text-blue underline-offset-2 hover:underline">Upgrade to premium</a>
  </p>
{:else}
  <EmptyStateCard
    icon={c.icon}
    tone="blue"
    eyebrow="Premium"
    title={c.title}
    message={c.message}
    actionLabel="Upgrade to premium"
    onAction={() => navTo('/upgrade')}
  />
{/if}
