/**
 * Motet - Chat Explorer - Custom Icons
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     Outlined icons Ant Design's set does not have, drawn to sit with it (1em
 *     square, currentColor):
 *     - BrainOutlined: the composer's Thinking select
 *     - BulbOffOutlined: Ant Design's bulb with a slash through it, a chat
 *       that is not remembered (the chat header's memory toggle and the
 *       conversation list's marker); the plain bulb is the Memory panel's icon
 *
 * Dependencies:
 *     - @ant-design/icons: Icon, which gives a custom SVG the anticon sizing,
 *       alignment and color rules
 *
 * Usage:
 *     <BrainOutlined aria-hidden />
 *     <BulbOffOutlined aria-hidden />
 *
 * Notes:
 *     - BrainOutlined is stroked, not filled, so it reads at 12-16px like the
 *       outlined set. BulbOffOutlined is the outlined bulb's own path, masked
 *       where the slash crosses it; each instance gets its own mask id.
 */
import { useId, type SVGProps } from "react";
import Icon from "@ant-design/icons";
import type { GetProps } from "antd";

type IconProps = Partial<GetProps<typeof Icon>>;

const BrainSvg = (props: SVGProps<SVGSVGElement>) => (
  <svg
    viewBox="0 0 24 24"
    width="1em"
    height="1em"
    fill="none"
    stroke="currentColor"
    strokeWidth={1.8}
    strokeLinecap="round"
    strokeLinejoin="round"
    {...props}
  >
    <path d="M12 4.6C11 3 8.6 2.8 7.4 4.4 5.4 4.3 4.1 6.2 4.8 7.9 3.2 8.8 3 11.2 4.4 12.3 3.4 13.8 4 16 5.7 16.5 5.8 18.5 7.8 19.8 9.6 19 10.4 20.2 11.4 20.4 12 20" />
    <path d="M12 4.6C13 3 15.4 2.8 16.6 4.4 18.6 4.3 19.9 6.2 19.2 7.9 20.8 8.8 21 11.2 19.6 12.3 20.6 13.8 20 16 18.3 16.5 18.2 18.5 16.2 19.8 14.4 19 13.6 20.2 12.6 20.4 12 20" />
    <path d="M12 4.6V20" />
    <path d="M7.8 8.8C9 8.8 9.8 9.6 9.8 10.9" />
    <path d="M16.2 8.8C15 8.8 14.2 9.6 14.2 10.9" />
    <path d="M7.4 14.1C8.7 13.6 9.8 14.3 10 15.5" />
    <path d="M16.6 14.1C15.3 13.6 14.2 14.3 14 15.5" />
  </svg>
);

/** Ant Design's BulbOutlined path (viewBox 64 64 896 896). */
const BULB_PATH =
  "M632 888H392c-4.4 0-8 3.6-8 8v32c0 17.7 14.3 32 32 32h192c17.7 0 32-14.3 32-32v-32c0-4.4-3.6-8-8-8zM512 64c-181.1 0-328 146.9-328 328 0 121.4 66 227.4 164 284.1V792c0 17.7 14.3 32 32 32h264c17.7 0 32-14.3 32-32V676.1c98-56.7 164-162.7 164-284.1 0-181.1-146.9-328-328-328zm127.9 549.8L604 634.6V752H420V634.6l-35.9-20.8C305.4 568.3 256 484.5 256 392c0-141.4 114.6-256 256-256s256 114.6 256 256c0 92.5-49.4 176.3-128.1 221.8z";

const BulbOffSvg = (props: SVGProps<SVGSVGElement>) => {
  const maskId = `bulb-off-${useId().replace(/:/g, "")}`;
  return (
    <svg viewBox="64 64 896 896" width="1em" height="1em" fill="currentColor" {...props}>
      <mask id={maskId}>
        <rect x="64" y="64" width="896" height="896" fill="white" />
        <line x1="150" y1="120" x2="874" y2="904" stroke="black" strokeWidth="150" strokeLinecap="round" />
      </mask>
      <path d={BULB_PATH} mask={`url(#${maskId})`} />
      <line x1="150" y1="120" x2="874" y2="904" stroke="currentColor" strokeWidth="64" strokeLinecap="round" />
    </svg>
  );
};

export function BrainOutlined(props: IconProps) {
  return <Icon component={BrainSvg} {...props} />;
}

export function BulbOffOutlined(props: IconProps) {
  return <Icon component={BulbOffSvg} {...props} />;
}
