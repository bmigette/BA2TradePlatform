import { BrowserRouter, Routes, Route } from 'react-router-dom';
import Layout from './components/layout/Layout';
import Dashboard from './pages/Dashboard';
import Datasets from './pages/Datasets';
import DatasetDetails from './pages/DatasetDetails';
import Training from './pages/Training';
import JobDetails from './pages/JobDetails';
import Models from './pages/Models';
import ModelDetails from './pages/ModelDetails';
import Backtesting from './pages/Backtesting';
import Settings from './pages/Settings';
import SavedData from './pages/SavedData';
import Tools from './pages/Tools';
import CacheManagement from './pages/CacheManagement';
import WalkForward from './pages/WalkForward';
import WalkForwardNew from './pages/WalkForwardNew';
import WalkForwardDetail from './pages/WalkForwardDetail';
import MultiExpert from './pages/MultiExpert';
import MultiExpertNew from './pages/MultiExpertNew';
import MultiExpertDetail from './pages/MultiExpertDetail';

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Layout />}>
          <Route index element={<Dashboard />} />
          <Route path="dashboard" element={<Dashboard />} />
          <Route path="datasets" element={<Datasets />} />
          <Route path="datasets/:id" element={<DatasetDetails />} />
          <Route path="training" element={<Training />} />
          <Route path="training/:id" element={<JobDetails />} />
          <Route path="models" element={<Models />} />
          <Route path="models/:id" element={<ModelDetails />} />
          <Route path="backtesting" element={<Backtesting />} />
          <Route path="walk-forward" element={<WalkForward />} />
          <Route path="walk-forward/new" element={<WalkForwardNew />} />
          <Route path="walk-forward/:id" element={<WalkForwardDetail />} />
          <Route path="multi-expert" element={<MultiExpert />} />
          <Route path="multi-expert/new" element={<MultiExpertNew />} />
          <Route path="multi-expert/:id" element={<MultiExpertDetail />} />
          <Route path="tools" element={<Tools />} />
          <Route path="saved-data" element={<SavedData />} />
          <Route path="cache" element={<CacheManagement />} />
          <Route path="settings" element={<Settings />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}

export default App;
