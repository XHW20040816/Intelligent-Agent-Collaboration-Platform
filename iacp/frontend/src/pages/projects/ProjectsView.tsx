import { AclGrantModal } from './AclGrantModal';
import { ProjectDetailModal } from './ProjectDetailModal';
import { ProjectTableCard } from './ProjectTableCard';
import { TransferModal } from './TransferModal';
import { UploadPanel } from './UploadPanel';

/** 项目页骨架：上传区 + 列表 + 详情/转交/授权三个弹窗 */
export function ProjectsView() {
  return (
    <>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/projects.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Project Space · 代码与产物的容器</div>
          <h2 className="page-art-title">项目列表</h2>
          <p className="page-art-sub">上传源码、浏览产物；每一座庭院，都是意图落地之处。</p>
        </div>
      </div>

      <UploadPanel />
      <ProjectTableCard />

      <ProjectDetailModal />
      <TransferModal />
      <AclGrantModal />
    </>
  );
}
