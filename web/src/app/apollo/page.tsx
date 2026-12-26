import type { Metadata } from "next";
import { Apollo } from "./apollo";

export const metadata: Metadata = { title: "Apollo.io · AG FinTax Growth Suite" };

export default function ApolloPage() {
  return <Apollo />;
}
