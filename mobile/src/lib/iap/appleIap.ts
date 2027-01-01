/**
 * StoreKit 2 through @capgo/native-purchases (iOS only). Every purchase carries
 * appAccountToken = the Astraphe AI user id, and the signed transaction (jwsRepresentation)
 * goes to the backend, which verifies it against Apple's root certificate before it
 * grants anything. Nothing here is called on the web.
 */
import { NativePurchases, PURCHASE_TYPE, type Product, type Transaction } from '@capgo/native-purchases';

export type StoreProduct = Pick<Product, 'identifier' | 'title' | 'priceString' | 'price' | 'currencyCode'>;

/** Cancelled by the user in Apple's sheet: not an error to show. */
export class PurchaseCancelled extends Error {}

function jwsOf(list: Transaction[]): string[] {
  return list.map((t) => t.jwsRepresentation).filter((j): j is string => typeof j === 'string' && j.length > 0);
}

export async function loadProducts(ids: string[]): Promise<StoreProduct[]> {
  if (!ids.length) return [];
  const { products } = await NativePurchases.getProducts({ productIdentifiers: ids, productType: PURCHASE_TYPE.SUBS });
  return products;
}

/** Buy a subscription. Resolves to the signed transaction (JWS) to send to the server. */
export async function purchase(productId: string, appAccountToken: string): Promise<string> {
  let t: Transaction;
  try {
    t = await NativePurchases.purchaseProduct({
      productIdentifier: productId,
      productType: PURCHASE_TYPE.SUBS,
      appAccountToken,
      quantity: 1
    });
  } catch (e) {
    const msg = String((e as { message?: string })?.message ?? e).toLowerCase();
    if (msg.includes('cancel')) throw new PurchaseCancelled('cancelled');
    throw e;
  }
  if (!t?.jwsRepresentation) throw new Error('The App Store returned no signed transaction.');
  return t.jwsRepresentation;
}

/** The subscriptions this Apple ID currently has (signed), for linking and Restore Purchases. */
export async function currentEntitlements(): Promise<string[]> {
  const { purchases } = await NativePurchases.getPurchases({
    productType: PURCHASE_TYPE.SUBS,
    onlyCurrentEntitlements: true
  });
  return jwsOf(purchases);
}

/** Restore Purchases (App Review Guideline 3.1.1): sync with the App Store, then read. */
export async function restore(): Promise<string[]> {
  await NativePurchases.restorePurchases();
  return currentEntitlements();
}

/** StoreKit's storefront is the US one. The web link-out is allowed only there. */
export async function isUSStorefront(): Promise<boolean> {
  try {
    const { countryCode } = await NativePurchases.getStorefront();
    return countryCode === 'USA' || countryCode === 'US';
  } catch {
    return false;
  }
}

export async function manageSubscriptions(): Promise<void> {
  await NativePurchases.manageSubscriptions();
}
