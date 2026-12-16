/**
 * Motet - Chat Explorer - Rail View
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-13
 *
 * Description:
 *     The frame of one view in the right rail (Activity, Files, Memory,
 *     Lockbox): a header row with the view's title and its actions
 *     (reload, a ⋯ menu), and a body that scrolls on its own below it.
 *
 * Dependencies:
 *     - Ant Design: Typography for the title
 *
 * Usage:
 *     <RailView title="Memory · Sales" extra={<Button icon={<ReloadOutlined />} />}>
 *       ...the view's content...
 *     </RailView>
 *
 * Notes:
 *     - The rail (RightSidebar) shows one view at a time and keeps the others
 *       mounted but hidden, so a view keeps its filter and scroll position.
 *     - The section is a labelled region named by the title.
 */
import type { ReactNode } from "react";
import { Typography } from "antd";

const { Text } = Typography;

export interface RailViewProps {
  title: string;
  /** Actions at the right of the header row. */
  extra?: ReactNode;
  children: ReactNode;
}

export function RailView({ title, extra, children }: RailViewProps) {
  return (
    <section className="rail-view" aria-label={title}>
      <div className="rail-view-header">
        <Text strong className="rail-view-title" ellipsis={{ tooltip: title }}>
          {title}
        </Text>
        {extra ? <div className="rail-view-extra">{extra}</div> : null}
      </div>
      <div className="rail-view-body">{children}</div>
    </section>
  );
}
