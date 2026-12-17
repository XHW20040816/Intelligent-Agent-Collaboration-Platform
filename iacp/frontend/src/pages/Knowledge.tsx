import { KnowledgeProvider } from './knowledge/KnowledgeProvider';
import { KnowledgeView } from './knowledge/KnowledgeView';

/** 知识库页面入口：只负责把 Context 挂上，具体分区见 ./knowledge/* */
export default function Knowledge() {
  return (
    <KnowledgeProvider>
      <KnowledgeView />
    </KnowledgeProvider>
  );
}
