import { ProjectsProvider } from './projects/ProjectsProvider';
import { ProjectsView } from './projects/ProjectsView';

/** 项目页入口：只负责挂 Context，具体面板见 ./projects/* */
export default function Projects() {
  return (
    <ProjectsProvider>
      <ProjectsView />
    </ProjectsProvider>
  );
}
