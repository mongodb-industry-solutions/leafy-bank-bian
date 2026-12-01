"use client";

import Card from "@leafygreen-ui/card";
import Badge from "@leafygreen-ui/badge";
import Code from "@leafygreen-ui/code";
import { H2, Subtitle, Body } from "@leafygreen-ui/typography";
import { FEATURES } from "./featuresContent";
import styles from "./PaymentsGuide.module.css";

export default function BehindTheScenesTab() {
  return (
    <>
      <section className={styles.section}>
        <div className={styles.sectionHead}>
          <H2>MongoDB features in use</H2>
          <Body className={`${styles.muted} ${styles.desc}`}>
            The snippets come from the backend code, trimmed for reading. Each names its source file.
          </Body>
        </div>
        <nav aria-label="MongoDB features" className={styles.toc}>
          {FEATURES.map((f) => (
            <a key={f.id} href={`#bts-${f.id}`} className={styles.pill}>{f.short}</a>
          ))}
        </nav>
        {FEATURES.map((f) => (
          <Card key={f.id} id={`bts-${f.id}`} className={styles.feature}>
            <div className={styles.stageHead}>
              <Subtitle as="h3">{f.title}</Subtitle>
              <Badge variant="lightgray">{f.stage}</Badge>
            </div>
            <Body className={`${styles.muted} ${styles.desc}`}>{f.why}</Body>
            <Code language={f.language} copyButtonAppearance="hover">{f.code}</Code>
            <Body className={styles.source}>
              Source: <code className={styles.chip}>{f.source}</code>
            </Body>
            {f.tryIt && <Body className={`${styles.tryIt} ${styles.desc}`}><strong>See it:</strong> {f.tryIt}</Body>}
            {f.tip && <Body className={`${styles.tryIt} ${styles.desc}`}><strong>Tip:</strong> {f.tip}</Body>}
            {f.note && <Body className={styles.source}>{f.note}</Body>}
          </Card>
        ))}
      </section>
    </>
  );
}
