# Licensing

ASTRAPHE is **source-available, free for personal and noncommercial use**. It is not "open source" in the OSI sense, because the license doesn't allow commercial use.

This page is a plain-language summary. The license texts are what count: if this page and a license disagree, the license wins. This is not legal advice.

## Two licenses, split at one commit

| Code | License |
|---|---|
| Everything up to and including the commit tagged [`apache-2.0-final`](https://github.com/sbalbale/astraphe-ai-coach/tree/apache-2.0-final) (`8fdba04`, 2026-12-29) | [Apache License 2.0](https://github.com/sbalbale/astraphe-ai-coach/blob/apache-2.0-final/LICENSE) |
| Every commit after that tag | [PolyForm Noncommercial License 1.0.0](./LICENSE) |

**The Apache-2.0 grant is not withdrawn.** Anyone who has a copy of the code as of `apache-2.0-final`, or who checks out that tag, can keep using, changing and distributing that version under Apache-2.0 forever, including commercially. Later versions, as a whole, are offered under PolyForm Noncommercial; code that already existed at the tag stays available under Apache-2.0 from the tagged version.

To get the last Apache-2.0 version:

```sh
git checkout apache-2.0-final
```

## What the PolyForm Noncommercial license allows

You may use, copy, change and share ASTRAPHE (after `apache-2.0-final`) for any **noncommercial purpose**, for example:

- **Personal use:** running it for yourself, your family or your friends, at no charge.
- **Self-hosting:** running your own private instance on your own hardware or cloud account, as long as you aren't selling access to it or using it in a business.
- **Hobby and learning:** studying the code, experimenting, and building hobby projects on top of it.
- **Research:** research and testing for the benefit of public knowledge, without an anticipated commercial application.
- **Noncommercial organizations:** use by a charity, school or university, public research organization, public safety or health organization, environmental protection organization, or government institution.

If you share copies, with or without changes, you must pass on the license terms (or their URL) and this line from [`LICENSE`](./LICENSE):

```
Required Notice: Copyright (c) 2026 Sean Balbale (https://github.com/sbalbale/astraphe-ai-coach)
```

## What it doesn't allow

**Commercial use needs a separate license.** That includes, for example:

- running ASTRAPHE (or a modified version) as a paid or ad-supported service;
- selling it, or bundling it into a product you sell;
- using it inside a for-profit business, including internally.

To ask about a commercial license, contact **[LICENSING CONTACT EMAIL]**.

## Names and logos

The license covers the code only. It doesn't give you any right to use the ASTRAPHE name or logo. See [TRADEMARKS.md](./TRADEMARKS.md).

## Third-party code

Code and assets that ASTRAPHE includes from other projects keep their own licenses. For example, the vendored Grafana dashboards are listed with their licenses in [`infrastructure/observability/grafana/dashboards/NOTICE.md`](./infrastructure/observability/grafana/dashboards/NOTICE.md), and npm and Python dependencies carry their own license files. Nothing on this page changes those licenses.

## Contributions

Contributions after `apache-2.0-final` are accepted under the [Contributor License Agreement](./docs/CLA.md). It lets the project keep offering the code under PolyForm Noncommercial and also license it commercially or under other terms later. See [CONTRIBUTING.md](./CONTRIBUTING.md).
