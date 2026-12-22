import { Routes } from '@angular/router';
import { csmGuard } from './core/csm.guard';

export const routes: Routes = [
  { path: '', pathMatch: 'full', redirectTo: 'runs' },
  {
    path: 'runs',
    canActivate: [csmGuard],
    loadComponent: () => import('./runs/runs.component').then((m) => m.RunsComponent),
    title: 'Runs · ResolveDesk',
  },
  {
    path: 'queue',
    canActivate: [csmGuard],
    loadComponent: () => import('./queue/queue.component').then((m) => m.QueueComponent),
    title: 'Queue · ResolveDesk',
  },
  {
    path: 'runs/:id',
    canActivate: [csmGuard],
    loadComponent: () => import('./run-detail/run-detail.component').then((m) => m.RunDetailComponent),
    title: 'Run · ResolveDesk',
  },
  {
    path: 'chat',
    loadComponent: () => import('./client-chat/client-chat.component').then((m) => m.ClientChatComponent),
    title: 'Support chat · Platform',
  },
  {
    path: 'chat/:id',
    loadComponent: () => import('./client-chat/client-chat.component').then((m) => m.ClientChatComponent),
    title: 'Support chat · Platform',
  },
  {
    path: 'no-access',
    loadComponent: () => import('./no-access/no-access.component').then((m) => m.NoAccessComponent),
    title: 'No access · ResolveDesk',
  },
  {
    path: 'product-support',
    loadComponent: () => import('./product-support/product-support.component').then((m) => m.ProductSupportComponent),
    title: 'Product Support | ResolveDesk',
  },
  { path: '**', redirectTo: 'runs' },
];
