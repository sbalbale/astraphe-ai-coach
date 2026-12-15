import { Capacitor } from '@capacitor/core';
import { Health } from '@interval-health/capacitor-health';
import { reportError } from '$lib/clientLog';

export class HealthIntegration {
  static isAvailable(): boolean {
    return Capacitor.isNativePlatform();
  }

  static async requestPermissions(): Promise<boolean> {
    if (!this.isAvailable()) {
      console.warn('HealthKit is not available on the web. Simulating success.');
      return true; // Simulate success on web for dev
    }

    try {
      await Health.requestAuthorization({
        read: ['sleep', 'heartRate', 'workout'],
        write: []
      });
      return true;
    } catch (e) {
      reportError(e, 'health.requestPermissions');
      return false;
    }
  }

  /**
   * Nothing to send yet: no HealthKit samples are read here, and the backend has no HealthKit
   * ingest (there is no /v1/biometrics/sync; posting there always 404'd). Apple Health shows as
   * "Soon" on Connected apps until this reads real days and posts them to /v1/biometrics/daily.
   */
  static async syncRecentData(): Promise<null> {
    return null;
  }
}
